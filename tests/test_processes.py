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


def test_status_shows_a_killed_run_as_interrupted(held: Project) -> None:
    holder, run_id = start_holding(held)
    try:
        running = cli(held, "status", run_id)
        out, err = running.communicate(timeout=60)
        assert running.returncode == 0, out + err
        assert "status=running" in out  # the runner holds the lock
    finally:
        holder.kill()  # SIGKILL / TerminateProcess: nothing is recorded
        holder.communicate(timeout=60)
        (held.root / "release").write_text("x")
    wait_for((held.root / "finished").exists, "the orphaned task")

    for arguments in (("status", run_id), ("status",)):
        status = cli(held, *arguments)
        out, err = status.communicate(timeout=60)
        assert status.returncode == 0, out + err
        assert "interrupted" in out and "running" not in out, out
    assert held.store.get_run(run_id).status == Status.RUNNING  # only the display changed

    assert held.engine().resume(run_id).ok
    after = cli(held, "status", run_id)
    out, _ = after.communicate(timeout=60)
    assert "status=success" in out


# A process that reports SIGTERM in a file. `ready` appears once the handler is installed.
TERM_AWARE = '''
import signal, sys, time
from pathlib import Path

name = sys.argv[1]
mode = sys.argv[2]

def on_term(signum, frame):
    Path(name + ".term").write_text("asked to stop")
    if mode == "obey":
        sys.exit(0)

signal.signal(signal.SIGTERM, on_term)
Path(name + ".pid").write_text(str(__import__("os").getpid()))
Path(name + ".ready").write_text("x")
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    time.sleep(0.02)
'''


@pytest.fixture
def term_aware(project: Project) -> Project:
    (project.root / "term_aware.py").write_text(TERM_AWARE, encoding="utf-8")
    return project


@posix_only
def test_a_timed_out_task_is_asked_to_stop_before_it_is_killed(term_aware: Project) -> None:
    started = time.monotonic()
    summary = term_aware.run(
        f"""
        tasks:
          polite:
            shell: ["{sys.executable}", term_aware.py, polite, obey]
            timeout: 5
            grace_period: 60
        """
    )
    assert summary.tasks == {"polite": Status.FAILED}
    assert term_aware.tasks(summary.run_id)["polite"].error == "timed out after 5s"
    assert (term_aware.root / "polite.term").read_text() == "asked to stop"
    assert time.monotonic() - started < 30  # it left on SIGTERM; nobody waited for the grace period
    assert not is_running(int((term_aware.root / "polite.pid").read_text()))


@posix_only
def test_a_task_that_ignores_sigterm_is_killed_after_the_grace_period(term_aware: Project) -> None:
    summary = term_aware.run(
        f"""
        tasks:
          stubborn:
            shell: ["{sys.executable}", term_aware.py, stubborn, ignore]
            timeout: 5
            grace_period: 0.5
        """
    )
    assert summary.tasks == {"stubborn": Status.FAILED}
    assert (term_aware.root / "stubborn.term").exists()  # it was asked first
    assert not is_running(int((term_aware.root / "stubborn.pid").read_text()))  # reaped by the engine
    assert 5.4 <= term_aware.tasks(summary.run_id)["stubborn"].duration < 30


@posix_only
def test_grace_period_zero_kills_at_once(term_aware: Project) -> None:
    summary = term_aware.run(
        f"""
        tasks:
          now:
            shell: ["{sys.executable}", term_aware.py, now, ignore]
            timeout: 2
            grace_period: 0
        """
    )
    assert summary.tasks == {"now": Status.FAILED}
    assert not is_running(int((term_aware.root / "now.pid").read_text()))
    assert term_aware.tasks(summary.run_id)["now"].duration < 20


@posix_only
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_background_processes_are_stopped_after_every_attempt(term_aware: Project, outcome: str) -> None:
    # The step returns at once and leaves a process behind, as `server &` would.
    last = "true" if outcome == "success" else "false"
    term_aware.write(
        f"""
        tasks:
          leaky:
            shell: '"{sys.executable}" term_aware.py orphan obey & while [ ! -f orphan.ready ]; do sleep 0.05; done; {last}'
            grace_period: 30
        """
    )
    started = time.monotonic()
    summary = term_aware.run((term_aware.root / "workflow.yml").read_text(encoding="utf-8"))
    assert summary.tasks == {"leaky": Status.SUCCESS if outcome == "success" else Status.FAILED}
    # No waiting here: the group is gone by the time the attempt is recorded.
    assert (term_aware.root / "orphan.term").read_text() == "asked to stop"
    assert time.monotonic() - started < 25
    if outcome == "failure":
        assert term_aware.tasks(summary.run_id)["leaky"].error.startswith("exit code 1")


@posix_only
def test_background_processes_that_ignore_sigterm_are_killed(term_aware: Project) -> None:
    term_aware.write(
        f"""
        tasks:
          leaky:
            shell: '"{sys.executable}" term_aware.py orphan ignore & while [ ! -f orphan.ready ]; do sleep 0.05; done'
            grace_period: 0.3
        """
    )
    summary = term_aware.run((term_aware.root / "workflow.yml").read_text(encoding="utf-8"))
    assert summary.ok
    orphan = int((term_aware.root / "orphan.pid").read_text())
    wait_for(lambda: not is_alive(orphan), "the background process to be killed")


def is_alive(pid: int) -> bool:
    """Like ``is_running``, but a zombie that nobody has collected yet does not count."""
    if not is_running(pid):
        return False
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():  # Linux
        return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(result.stdout.strip()) and not result.stdout.strip().startswith("Z")


@posix_only
def test_ctrl_c_gives_tasks_the_grace_period(term_aware: Project) -> None:
    term_aware.write(
        f"""
        tasks:
          polite:
            shell: ["{sys.executable}", term_aware.py, polite, obey]
            grace_period: 60
        """
    )
    runner = cli(term_aware, "run", "workflow.yml")
    wait_for((term_aware.root / "polite.ready").exists, "the task")
    runner.send_signal(signal.SIGINT)
    out, err = runner.communicate(timeout=60)
    assert runner.returncode == 130, out + err
    assert (term_aware.root / "polite.term").read_text() == "asked to stop"


@posix_only
def test_a_group_of_uncollected_processes_counts_as_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS refuses to signal a group that only holds zombies; that must not look like a live group."""
    from flowrunner import executor

    calls: list[int] = []

    def refuse(group: int, number: int) -> None:
        calls.append(number)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(executor, "_killpg", refuse)
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    process.wait(timeout=60)
    started = time.monotonic()
    executor.stop_process_tree(process, grace=30)
    assert time.monotonic() - started < 10  # it did not sit out the grace period
    assert calls == [signal.SIGTERM]
    assert executor._signal_group(process.pid, 0) is False
