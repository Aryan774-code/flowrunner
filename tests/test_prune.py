"""Tests for ``flowrunner prune``."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from flowrunner.cli import main
from flowrunner.loader import parse_workflow
from flowrunner.locks import RunLock
from flowrunner.store import Store

WORKFLOW = parse_workflow({"name": "demo", "tasks": {"a": {"shell": "echo"}, "b": {"shell": "echo", "needs": "a"}}})


def make_runs(state: Path, ages_in_days: list[float]) -> list[str]:
    """Create one finished run per age, with a log directory. Returns the ids, newest first."""
    ids = []
    with Store(state / "flowrunner.db") as store:
        for index, age in enumerate(ages_in_days):
            run_id = f"run-{index}"
            created = datetime.now(timezone.utc) - timedelta(days=age)
            store.create_run(run_id, WORKFLOW, {})
            store.update_run(run_id, status="success")
            store._conn.execute("UPDATE runs SET created_at = ? WHERE id = ?",
                                (created.isoformat(timespec="milliseconds"), run_id))
            run_dir = state / "runs" / run_id
            run_dir.mkdir(parents=True)
            (run_dir / "run.lock").touch()
            (run_dir / "a.log").write_text("--- attempt 1 ---\nhello\n", encoding="utf-8")
            (run_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
            ids.append(run_id)
    return ids


def remaining(state: Path) -> tuple[list[str], list[str]]:
    with Store(state / "flowrunner.db") as store:
        rows = [run.id for run in store.list_runs(limit=None)]
        tasks = [row[0] for row in store._conn.execute("SELECT DISTINCT run_id FROM task_runs ORDER BY run_id")]
    directories = sorted(path.name for path in (state / "runs").iterdir())
    assert sorted(rows) == tasks, "task rows must go with their run"
    return rows, directories


def prune(state: Path, *argv: str) -> int:
    return main(["prune", *argv, "--state-dir", str(state)])


def test_keep_removes_all_but_the_newest_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_runs(tmp_path, [0, 1, 2, 3, 4])
    assert prune(tmp_path, "--keep", "2") == 0
    out = capsys.readouterr().out
    assert "Removed 3 run(s); 2 kept." in out
    assert remaining(tmp_path) == (["run-0", "run-1"], ["run-0", "run-1"])
    assert all(run_id in out for run_id in ("run-2", "run-3", "run-4"))

    assert prune(tmp_path, "--keep", "5") == 0
    assert "Removed 0 run(s); 2 kept." in capsys.readouterr().out
    assert prune(tmp_path, "--keep", "0") == 0
    assert remaining(tmp_path) == ([], [])


def test_older_than_removes_by_age(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_runs(tmp_path, [0, 10, 29.9, 30.1, 400])
    assert prune(tmp_path, "--older-than", "30d") == 0
    assert "Removed 2 run(s); 3 kept." in capsys.readouterr().out
    assert remaining(tmp_path)[0] == ["run-0", "run-1", "run-2"]
    assert prune(tmp_path, "--older-than", "12h") == 0
    assert remaining(tmp_path) == (["run-0"], ["run-0"])


def test_dry_run_changes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_runs(tmp_path, [0, 1, 2])
    assert prune(tmp_path, "--keep", "1", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Would remove 2 run(s); 1 kept." in out and "run-2" in out
    assert remaining(tmp_path) == (["run-0", "run-1", "run-2"], ["run-0", "run-1", "run-2"])


def test_runs_that_are_being_executed_are_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_runs(tmp_path, [0, 1, 2])
    with RunLock(tmp_path / "runs" / "run-1" / "run.lock", "run-1"):
        assert prune(tmp_path, "--keep", "0", "--dry-run") == 0
        assert "Skipped 1 run(s) that are being executed: run-1" in capsys.readouterr().out
        assert prune(tmp_path, "--keep", "0") == 0
        out = capsys.readouterr().out
    assert "Removed 2 run(s); 1 kept." in out
    assert "Skipped 1 run(s) that are being executed: run-1" in out
    assert remaining(tmp_path) == (["run-1"], ["run-1"])
    assert (tmp_path / "runs" / "run-1" / "a.log").exists()

    assert prune(tmp_path, "--keep", "0") == 0  # free now
    assert remaining(tmp_path) == ([], [])


def test_runs_without_a_directory_and_stray_directories(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_runs(tmp_path, [0, 1])
    (tmp_path / "runs" / "run-1" / "a.log").unlink()
    (tmp_path / "runs" / "run-1" / "events.jsonl").unlink()
    (tmp_path / "runs" / "run-1" / "run.lock").unlink()
    (tmp_path / "runs" / "run-1").rmdir()
    (tmp_path / "runs" / "not-a-run").mkdir()  # nothing in the database points here
    assert prune(tmp_path, "--keep", "0") == 0
    assert remaining(tmp_path) == ([], ["not-a-run"])


def test_a_run_whose_files_cannot_be_deleted_is_still_recorded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    make_runs(tmp_path, [0, 1, 2])
    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.parent.name == "run-1" and path.name == "a.log":
            raise PermissionError(13, "The file is open", str(path))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    assert prune(tmp_path, "--keep", "0", "--json") == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert (report["removed"], report["kept"]) == (["run-0", "run-2"], 1)
    assert len(report["problems"]) == 1 and "The file is open" in report["problems"][0]
    assert "warning: could not remove" in captured.err
    assert remaining(tmp_path) == (["run-1"], ["run-1"])

    monkeypatch.undo()
    assert prune(tmp_path, "--keep", "0") == 0
    assert remaining(tmp_path) == ([], [])


@pytest.mark.parametrize("crash", ["files", "row", "directory"])
def test_a_prune_that_is_killed_is_finished_by_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str
) -> None:
    run_id = "20260101-120000-a1b2c3"
    make_runs(tmp_path, [1])
    with Store(tmp_path / "flowrunner.db") as store:
        store.create_run(run_id, WORKFLOW, {})
    (tmp_path / "runs" / "run-0").rename(tmp_path / "runs" / run_id)

    class Killed(BaseException):
        pass

    def killed(*_: object, **__: object) -> None:
        raise Killed

    target = {"files": (Path, "unlink"), "row": (Store, "delete_run"), "directory": (shutil, "rmtree")}[crash]
    monkeypatch.setattr(*target, killed)
    with pytest.raises(Killed):
        prune(tmp_path, "--keep", "0")
    monkeypatch.undo()
    with Store(tmp_path / "flowrunner.db") as store:
        recorded = [run.id for run in store.list_runs(limit=None)]
    assert (run_id in recorded) == (crash != "directory")

    run_dir = tmp_path / "runs" / run_id
    an_hour_and_a_bit_ago = time.time() - 3700
    os.utime(run_dir, (an_hour_and_a_bit_ago, an_hour_and_a_bit_ago))
    assert prune(tmp_path, "--keep", "0") == 0
    assert remaining(tmp_path) == ([], [])


def test_a_directory_without_a_run_stays_unless_it_is_surely_empty(tmp_path: Path) -> None:
    make_runs(tmp_path, [0])
    runs = tmp_path / "runs"
    names = {"old": "20260101-120000-aaaaaa", "new": "20260101-120000-bbbbbb", "log": "20260101-120000-cccccc",
             "held": "20260101-120000-dddddd", "other": "20260101"}
    for name in names.values():
        (runs / name).mkdir()
        (runs / name / "run.lock").touch()
    (runs / names["log"] / "a.log").write_text("somebody may want this", encoding="utf-8")
    for key in ("old", "log", "held", "other"):  # "new" may be a run that is not in the database yet
        os.utime(runs / names[key], (time.time() - 3700,) * 2)
    with RunLock(runs / names["held"] / "run.lock", names["held"]):
        assert prune(tmp_path, "--keep", "5", "--dry-run") == 0
        assert (runs / names["old"]).exists()
        assert prune(tmp_path, "--keep", "5") == 0
    assert remaining(tmp_path)[1] == sorted([names["new"], names["log"], names["held"], names["other"], "run-0"])


@pytest.mark.skipif(os.name != "nt", reason="junctions exist only on Windows")
def test_a_junction_is_removed_not_followed(tmp_path: Path) -> None:
    import _winapi

    make_runs(tmp_path, [0])
    precious = tmp_path / "precious"
    (tmp_path / "runs" / "run-0").rename(precious)
    _winapi.CreateJunction(str(precious), str(tmp_path / "runs" / "run-0"))
    assert prune(tmp_path, "--keep", "0") == 0
    assert remaining(tmp_path) == ([], [])
    assert (precious / "a.log").exists()


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs a privilege on Windows")
def test_a_linked_run_directory_is_unlinked_not_followed(tmp_path: Path) -> None:
    state = tmp_path / "state"
    make_runs(state, [0])
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("x", encoding="utf-8")
    run_dir = state / "runs" / "run-0"
    for path in run_dir.iterdir():
        path.unlink()
    run_dir.rmdir()
    run_dir.symlink_to(precious, target_is_directory=True)

    assert prune(state, "--keep", "0") == 0
    assert not run_dir.is_symlink()
    assert (precious / "keep.txt").exists()


def test_nothing_recorded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert prune(tmp_path / "empty", "--keep", "3") == 0
    assert "No runs recorded" in capsys.readouterr().out
    assert not (tmp_path / "empty").exists()


def test_prune_after_real_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "steps.py").write_text("def ping():\n    return 'pong'\n", encoding="utf-8")
    workflow = tmp_path / "tick.yml"
    workflow.write_text("tasks:\n  ping: {python: 'steps:ping'}\n", encoding="utf-8")
    state = tmp_path / "state"
    for _ in range(3):
        assert main(["run", str(workflow), "-q", "--state-dir", str(state)]) == 0
    capsys.readouterr()
    assert prune(state, "--keep", "1") == 0
    rows, directories = remaining(state)
    assert len(rows) == 1 and directories == rows
    assert main(["logs", rows[0], "--state-dir", str(state)]) == 0
    assert "==> ping <==" in capsys.readouterr().out
