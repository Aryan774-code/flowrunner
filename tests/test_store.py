"""Tests for the SQLite state store."""

from __future__ import annotations

import sqlite3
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
