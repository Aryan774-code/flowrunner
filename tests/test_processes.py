"""Behaviour that only shows between real processes: run locks, signals, closed pipes."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from conftest import Project
from flowrunner.errors import RunLockedError
from flowrunner.locks import RunLock
from flowrunner.models import Status

posix_only = pytest.mark.skipif(os.name == "nt", reason="uses POSIX signals and pipes")

# `hold` runs until a file named "release" appears, so tests never depend on timing.
HOLD_STEPS = '''
import os, time
from pathlib import Path

def hold():
    with open("calls", "a") as handle:
        handle.write("called\\n")
    Path("pid").write_text(str(os.getpid()))
    Path("started").write_text("x")
    deadline = time.monotonic() + 60
    while not Path("release").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("never released")
        time.sleep(0.02)
    Path("finished").write_text("x")

def touch(path):
    Path(path).write_text("x")
'''

HOLD_WORKFLOW = """
max_parallel: 1
tasks:
  hold: {python: "hold_steps:hold"}
  queued: {python: "hold_steps:touch", args: {path: queued.ran}}
"""


def wait_for(condition: Callable[[], bool], what: str, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


@pytest.fixture
def held(project: Project) -> Project:
    (project.root / "hold_steps.py").write_text(HOLD_STEPS, encoding="utf-8")
    project.write(HOLD_WORKFLOW)
    return project


def cli(project: Project, *argv: str) -> "subprocess.Popen[str]":
    """Start ``flowrunner`` in a new process."""
    # SIGINT is ignored in processes started from a background shell job; undo that.
    code = ("import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler);"
            "from flowrunner.cli import main; sys.exit(main(sys.argv[1:]))")
    return subprocess.Popen(
        [sys.executable, "-c", code, *argv, "--state-dir", str(project.state_dir)],
        cwd=project.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )


def start_holding(project: Project) -> "tuple[subprocess.Popen[str], str]":
    """Start a run in another process and wait until its first task is running."""
    process = cli(project, "run", "workflow.yml")
    wait_for((project.root / "started").exists, "the first task")
    return process, project.store.list_runs()[0].id


def test_run_lock_is_exclusive_and_reusable(tmp_path: Path) -> None:
    first, second = RunLock(tmp_path / "run.lock", "r1"), RunLock(tmp_path / "run.lock", "r1")
    with first:
        with pytest.raises(RunLockedError, match="run r1 is already being executed"):
            second.acquire()
    with second:
        pass
    second.release()  # releasing twice is harmless


def test_a_running_run_cannot_be_resumed_by_another_process(held: Project) -> None:
    holder, run_id = start_holding(held)
    try:
        other = cli(held, "resume", run_id)
        out, err = other.communicate(timeout=60)
        assert other.returncode == 2, out + err
        assert f"error: run {run_id} is already being executed by another process" in err
        assert held.store.get_run(run_id).resumes == 0  # the refused resume changed nothing
        assert held.tasks(run_id)["hold"].status == Status.RUNNING
    finally:
        (held.root / "release").write_text("x")
        out, err = holder.communicate(timeout=60)
    assert holder.returncode == 0, out + err


def test_only_one_of_several_simultaneous_resumes_wins(held: Project) -> None:
    run_id = held.run("tasks: {hold: {python: 'hold_steps:no_such_function'}}").run_id
    held.write(HOLD_WORKFLOW)
    contenders = [cli(held, "resume", run_id) for _ in range(4)]
    try:
        wait_for(lambda: sum(process.poll() is not None for process in contenders) == 3, "three refusals")
    finally:
        (held.root / "release").write_text("x")
        results = [(process, *process.communicate(timeout=60)) for process in contenders]
    assert sorted(process.returncode for process, _, _ in results) == [0, 2, 2, 2]
    assert sum("already being executed" in err for _, _, err in results) == 3
    assert (held.root / "calls").read_text().splitlines() == ["called"]
    assert held.store.get_run(run_id).resumes == 1


def test_the_lock_of_a_killed_process_does_not_linger(held: Project) -> None:
    holder, run_id = start_holding(held)
    holder.kill()  # SIGKILL / TerminateProcess: no chance to clean up
    holder.communicate(timeout=60)
    assert held.store.get_run(run_id).status == Status.RUNNING  # the database still says so

    # The orphaned task outlives its engine; let it end before running it again.
    (held.root / "release").write_text("x")
    wait_for((held.root / "finished").exists, "the orphaned task")
    summary = held.engine().resume(run_id)
    assert summary.ok
    assert (held.root / "calls").read_text().splitlines() == ["called", "called"]


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@posix_only
@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_interrupting_stops_tasks_and_leaves_a_resumable_run(held: Project, name: str) -> None:
    holder, run_id = start_holding(held)
    task_pid = int((held.root / "pid").read_text())
    holder.send_signal(getattr(signal, name))
    out, err = holder.communicate(timeout=60)

    assert holder.returncode == 130, out + err
    assert err.strip() == "interrupted"
    wait_for(lambda: not is_running(task_pid), "the task to be killed")
    tasks = held.tasks(run_id)
    assert (tasks["hold"].status, tasks["hold"].error) == (Status.FAILED, "cancelled")
    # It was waiting for a free worker and must not be started by the interrupt.
    assert tasks["queued"].status == Status.PENDING
    assert not (held.root / "queued.ran").exists()
    assert held.store.get_run(run_id).status == Status.FAILED

    (held.root / "release").write_text("x")
    assert held.engine().resume(run_id).ok
    assert (held.root / "queued.ran").exists()


@posix_only
def test_a_closed_output_pipe_does_not_abort_the_run(held: Project) -> None:
    holder, run_id = start_holding(held)
    assert holder.stdout is not None and holder.stderr is not None
    holder.stdout.close()  # what `flowrunner run ... | head -1` does
    (held.root / "release").write_text("x")
    errors = holder.stderr.read()
    holder.stderr.close()
    assert holder.wait(timeout=60) == 0, errors
    assert errors == ""
    assert held.store.get_run(run_id).status == Status.SUCCESS


@posix_only
def test_timeout_kills_processes_started_by_the_task(project: Project) -> None:
    project.write("tasks: {tree: {shell: 'sleep 60 & echo $! > pid; wait', timeout: 1}}")
    summary = project.run((project.root / "workflow.yml").read_text(encoding="utf-8"))
    assert summary.tasks == {"tree": Status.FAILED}
    grandchild = int((project.root / "pid").read_text())
    wait_for(lambda: not is_running(grandchild), "the grandchild to be killed")
