"""Tests for the SQLite state store."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from flowrunner.errors import FlowrunnerError, RunNotFoundError
from flowrunner.loader import parse_workflow
from flowrunner.models import Status, Workflow
from flowrunner.store import Store


def workflow(*task_ids: str) -> Workflow:
    tasks = {task_id: {"shell": "echo hi"} for task_id in task_ids}
    return parse_workflow({"name": "demo", "tasks": tasks})


@pytest.fixture
def store(tmp_path: Path):
    with Store(tmp_path / "state" / "flowrunner.db") as opened:
        yield opened


def test_create_run_inserts_pending_tasks_in_workflow_order(store: Store) -> None:
    store.create_run("run-1", workflow("b", "a", "c"), {"rows": 3})

    run = store.get_run("run-1")
    assert (run.workflow_name, run.status, run.params, run.resumes) == ("demo", Status.PENDING, {"rows": 3}, 0)
    tasks = store.get_tasks("run-1")
    assert [task.task_id for task in tasks] == ["b", "a", "c"]
    assert {task.status for task in tasks} == {Status.PENDING}


def test_updates_round_trip_including_json_output(store: Store) -> None:
    store.create_run("run-1", workflow("a"), {})
    store.update_task("run-1", "a", status=Status.SUCCESS, attempts=2, exit_code=0,
                      output={"rows": [1, 2]}, duration=1.25)
    store.update_run("run-1", status=Status.SUCCESS, params={"k": "v"})

    task = store.get_tasks("run-1")[0]
    assert (task.status, task.attempts, task.exit_code, task.output, task.duration) == (
        Status.SUCCESS, 2, 0, {"rows": [1, 2]}, 1.25,
    )
    assert store.get_run("run-1").params == {"k": "v"}


def test_unknown_columns_are_rejected(store: Store) -> None:
    store.create_run("run-1", workflow("a"), {})
    with pytest.raises(ValueError, match="unknown column"):
        store.update_task("run-1", "a", **{"status = 'x'; --": 1})


def test_state_survives_reopening_the_database(tmp_path: Path) -> None:
    path = tmp_path / "flowrunner.db"
    with Store(path) as first:
        first.create_run("run-1", workflow("a"), {})
        first.update_task("run-1", "a", status=Status.FAILED, error="boom")
    with Store(path) as second:
        assert second.get_tasks("run-1")[0].error == "boom"


def test_get_run_by_unique_prefix(store: Store) -> None:
    store.create_run("20260101-000000-aaaaaa", workflow("a"), {})
    store.create_run("20260101-000000-bbbbbb", workflow("a"), {})
    store.create_run("20260202-000000-cccccc", workflow("a"), {})

    assert store.get_run("202602").id == "20260202-000000-cccccc"
    with pytest.raises(FlowrunnerError, match="ambiguous"):
        store.get_run("20260101")
    with pytest.raises(RunNotFoundError):
        store.get_run("1999")
    with pytest.raises(RunNotFoundError):
        store.get_run("%")  # LIKE wildcards are escaped, not interpreted


def test_list_runs_is_newest_first_and_limited(store: Store) -> None:
    for index in range(5):
        store.create_run(f"run-{index}", workflow("a"), {})
    assert [run.id for run in store.list_runs(limit=3)] == ["run-4", "run-3", "run-2"]


def test_duplicate_run_id_rolls_back(store: Store) -> None:
    store.create_run("run-1", workflow("a"), {})
    with pytest.raises(sqlite3.IntegrityError):
        store.create_run("run-1", workflow("a", "b"), {})
    assert [task.task_id for task in store.get_tasks("run-1")] == ["a"]


def test_prepare_resume_keeps_successes_and_syncs_with_the_workflow(store: Store) -> None:
    store.create_run("run-1", workflow("a", "b", "c", "removed"), {})
    store.update_task("run-1", "a", status=Status.SUCCESS, attempts=1, output=7)
    store.update_task("run-1", "b", status=Status.FAILED, attempts=3, error="boom", exit_code=1)
    store.update_task("run-1", "c", status=Status.SKIPPED)

    reset = store.prepare_resume("run-1", workflow("a", "b", "c", "added"))

    assert reset == ["b", "c", "added"]
    tasks = {task.task_id: task for task in store.get_tasks("run-1")}
    assert list(tasks) == ["a", "b", "c", "added"]
    assert (tasks["a"].status, tasks["a"].output) == (Status.SUCCESS, 7)
    assert (tasks["b"].status, tasks["b"].attempts, tasks["b"].error, tasks["b"].exit_code) == (
        Status.PENDING, 0, None, None,
    )
    assert tasks["c"].status == Status.PENDING
    assert store.get_run("run-1").resumes == 1


def test_database_uses_wal_a_busy_timeout_and_a_schema_version(tmp_path: Path) -> None:
    from flowrunner.store import BUSY_TIMEOUT_SECONDS, SCHEMA_VERSION

    path = tmp_path / "flowrunner.db"
    with Store(path) as opened:
        assert opened.journal_mode == "wal"
        assert opened._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert opened._conn.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_SECONDS * 1000 >= 5000
        assert opened._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION >= 1
        assert opened._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with Store(path) as again:  # opening twice changes nothing
        assert again._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def hold_outside_wal(path: Path) -> sqlite3.Connection:
    """Create a database that is not in WAL mode yet and keep a write transaction open in it."""
    connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    connection.execute("CREATE TABLE other (x)")
    connection.execute("BEGIN IMMEDIATE")
    return connection


def test_opening_waits_while_another_process_opens_the_new_database(tmp_path: Path) -> None:
    # SQLite gives up on the switch to WAL at once, whatever the busy timeout is.
    path = tmp_path / "flowrunner.db"
    connection = hold_outside_wal(path)
    release = threading.Timer(0.5, connection.close)
    release.start()
    try:
        with Store(path) as opened:
            assert opened.journal_mode == "wal"
            assert opened.list_runs() == []
    finally:
        release.join()


def test_opening_gives_up_when_the_database_stays_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flowrunner.store.BUSY_TIMEOUT_SECONDS", 0.2)
    path = tmp_path / "flowrunner.db"
    connection = hold_outside_wal(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            Store(path)
    finally:
        connection.close()


def test_a_database_from_before_versions_were_stored_is_adopted(tmp_path: Path) -> None:
    from flowrunner.store import SCHEMA_VERSION

    path = tmp_path / "flowrunner.db"
    with Store(path) as opened:
        opened.create_run("run-1", workflow("a"), {"rows": 1})
        opened._conn.execute("PRAGMA user_version = 0")
        opened._conn.execute("PRAGMA journal_mode = DELETE")
    with Store(path) as upgraded:
        assert upgraded.get_run("run-1").params == {"rows": 1}
        assert upgraded._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_database_from_a_newer_version_is_refused(tmp_path: Path) -> None:
    from flowrunner.cli import main
    from flowrunner.store import SCHEMA_VERSION

    path = tmp_path / "flowrunner.db"
    with Store(path) as opened:
        opened.create_run("run-1", workflow("a"), {})
        opened._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(FlowrunnerError, match="written by a newer flowrunner"):
        Store(path)
    assert main(["status", "--state-dir", str(tmp_path)]) == 2
    connection = sqlite3.connect(path)
    try:  # refused without touching it
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert connection.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    finally:
        connection.close()


def test_a_reader_is_not_blocked_by_an_open_write_transaction(tmp_path: Path) -> None:
    path = tmp_path / "flowrunner.db"
    with Store(path) as writer, Store(path) as reader:
        writer.create_run("run-1", workflow("a"), {})
        writer._conn.execute("BEGIN IMMEDIATE")
        try:
            writer._conn.execute("UPDATE runs SET status = 'running' WHERE id = 'run-1'")
            assert reader.get_run("run-1").status == Status.PENDING  # the last committed state, at once
        finally:
            writer._conn.execute("ROLLBACK")


def test_delete_run_removes_its_tasks_and_list_runs_can_return_everything(store: Store) -> None:
    for index in range(25):
        store.create_run(f"run-{index:02d}", workflow("a", "b"), {})
    assert len(store.list_runs()) == 20
    assert len(store.list_runs(limit=None)) == 25
    store.delete_run("run-03")
    store.delete_run("no-such-run")  # harmless
    assert len(store.list_runs(limit=None)) == 24
    assert store.get_tasks("run-03") == []
    with pytest.raises(RunNotFoundError):
        store.get_run("run-03")
