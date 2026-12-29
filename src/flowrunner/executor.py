"""Run a single attempt of a task as a child process.

Both step kinds end up as a subprocess: shell steps directly, Python steps via
:mod:`flowrunner.pyrunner`. Output (stdout and stderr) is streamed straight
into a per-task log file, which avoids pipe-buffer deadlocks and keeps memory
use flat for chatty tasks.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from flowrunner.logs import attempt_header, task_file_stem
from flowrunner.models import Task

_POLL_SECONDS = 0.1
#: Seconds a task gets to finish after SIGTERM before it is killed (``grace_period``).
DEFAULT_GRACE_PERIOD = 5.0
_GROUP_POLL_SECONDS = 0.05
_PYRUNNER = str(Path(__file__).with_name("pyrunner.py"))
_ERROR_TAIL_CHARS = 300
_ERROR_TAIL_BYTES = 64 * 1024


@dataclass
class AttemptResult:
    """Outcome of one attempt."""

    ok: bool
    exit_code: int | None = None
    error: str | None = None
    output: Any = None
    duration: float = 0.0
    timed_out: bool = False
    cancelled: bool = False


def kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    """Kill ``process`` and everything it spawned, at once.

    Killing only the direct child is not enough: a shell step runs under a
    shell, and on Windows a virtualenv ``python.exe`` is a launcher that starts
    the real interpreter as a child.
    """
    if os.name == "nt":
        if process.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except OSError:
            pass
    else:
        _signal_group(process.pid, _SIGKILL)
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        pass


#: Not every platform defines these names; they are only used on POSIX.
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_killpg = getattr(os, "killpg", None)


def _signal_group(group: int, number: int) -> bool:
    """Signal a process group. Return False when there is nobody left to signal."""
    if _killpg is None:  # Windows
        return False
    try:
        _killpg(group, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Processes we may not signal (or, on macOS, only zombies): nothing we can do.
        return False
    except OSError:
        return False
    return True


def stop_process_tree(process: subprocess.Popen[bytes], grace: float = DEFAULT_GRACE_PERIOD) -> None:
    """Stop ``process`` and whatever it started: SIGTERM, a grace period, then SIGKILL.

    Every attempt runs in a process group of its own (POSIX). The group is
    signalled as a whole, so this also ends background processes that outlive
    the step's main process; it is therefore called after every attempt, not
    only when one is timed out or cancelled. A process that moved itself to
    another session (a real daemon) is not affected.

    Windows has no equivalent that is safe to use here, so a running process
    tree is killed at once and nothing is done after a normal exit.
    """
    if os.name == "nt":
        kill_process_tree(process)
        return
    group = process.pid
    process.poll()  # reap the leader, or its zombie keeps the group "alive"
    if _signal_group(group, signal.SIGTERM):
        deadline = time.monotonic() + max(0.0, grace)
        while True:
            process.poll()
            if not _signal_group(group, 0):
                break
            if time.monotonic() >= deadline:
                _signal_group(group, _SIGKILL)
                break
            time.sleep(_GROUP_POLL_SECONDS)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        process.kill()
        process.wait()


def _last_line(log_path: Path, offset: int) -> str:
    """Return the last non-empty line the attempt wrote to its log, if any."""
    try:
        with log_path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(offset, size - _ERROR_TAIL_BYTES))  # a chatty task may have written gigabytes
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][-_ERROR_TAIL_CHARS:] if lines else ""


def _start_section(log_file: BinaryIO, attempt: int, resume: int) -> int:
    """Write the header that separates attempts and return the offset after it."""
    if log_file.seek(0, os.SEEK_END) > 0:
        log_file.seek(-1, os.SEEK_END)
        if log_file.read(1) != b"\n":  # the previous attempt ended in the middle of a line
            log_file.write(b"\n")
    log_file.write(attempt_header(attempt, resume).encode() + b"\n")
    log_file.flush()
    return log_file.tell()


def run_attempt(
    task: Task,
    *,
    env: dict[str, str],
    cwd: Path,
    log_path: Path,
    work_dir: Path,
    attempt: int,
    context: dict[str, Any],
    sys_path: list[str],
    cancel: threading.Event,
    resume: int = 0,
) -> AttemptResult:
    """Execute one attempt of ``task`` and wait for it to finish.

    The attempt ends when the process exits, when ``task.timeout`` elapses or
    when ``cancel`` is set. In the last two cases the process tree is asked to
    stop and killed after ``task.grace_period``. ``resume`` is the number of
    times the run has been resumed; it only labels the log section.
    """
    grace = DEFAULT_GRACE_PERIOD if task.grace_period is None else task.grace_period
    started = time.monotonic()
    stem = task_file_stem(task.id)
    payload_path = work_dir / f"{stem}.payload.json"
    result_path = work_dir / f"{stem}.result.json"
    use_shell = False

    if task.python is not None:
        payload = {"target": task.python, "args": task.args, "context": context, "sys_path": sys_path}
        try:
            payload_path.write_text(json.dumps(payload, default=str), encoding="utf-8")
        except (TypeError, ValueError) as exc:
            return AttemptResult(ok=False, error=f"arguments are not JSON-serialisable: {exc}")
        result_path.unlink(missing_ok=True)
        # -P and the script path, not `-m`: with `-m` the task's working directory
        # comes first on sys.path, and a `json.py` there would replace the
        # standard library for the runner itself.
        command: str | list[str] = [sys.executable, "-P", _PYRUNNER, str(payload_path), str(result_path)]
    elif isinstance(task.shell, str):
        command, use_shell = task.shell, True
    else:
        command = list(task.shell or ())

    popen_kwargs: dict[str, Any] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True  # own process group, so the whole tree can be killed

    with log_path.open("a+b") as log_file:
        offset = _start_section(log_file, attempt, resume)
        try:
            process = subprocess.Popen(
                command,
                shell=use_shell,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )
        except (OSError, ValueError) as exc:  # ValueError: a null byte in an argument or variable
            payload_path.unlink(missing_ok=True)
            return AttemptResult(ok=False, error=f"could not start process: {exc}", duration=time.monotonic() - started)

        deadline = started + task.timeout if task.timeout is not None else None
        result = AttemptResult(ok=False)
        try:
            while True:
                try:
                    result.exit_code = process.wait(timeout=_POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if cancel.is_set():
                    result.cancelled = True
                    result.error = "cancelled"
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    result.timed_out = True
                    result.error = f"timed out after {task.timeout:g}s"
                    break
        finally:
            # Also after a normal exit: a step may leave background processes behind.
            if result.timed_out or result.cancelled or os.name != "nt":
                stop_process_tree(process, grace)
            elif process.poll() is None:  # an error in the loop above, on Windows
                kill_process_tree(process)

    result.duration = time.monotonic() - started
    try:
        if result.timed_out or result.cancelled:
            return result
        if result.exit_code != 0:
            detail = _last_line(log_path, offset)
            result.error = f"exit code {result.exit_code}" + (f": {detail}" if detail else "")
            return result
        if task.python is not None:
            try:
                result.output = json.loads(result_path.read_text(encoding="utf-8"))["output"]
            except (OSError, ValueError, KeyError) as exc:
                result.error = f"could not read step result: {exc}"
                return result
        result.ok = True
        return result
    finally:
        payload_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
