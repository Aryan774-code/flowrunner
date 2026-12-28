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
from typing import Any

from flowrunner.models import Task

_POLL_SECONDS = 0.1
_ERROR_TAIL_CHARS = 300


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
    """Terminate ``process`` and everything it spawned.

    Killing only the direct child is not enough: a shell step runs under a
    shell, and on Windows a virtualenv ``python.exe`` is a launcher that starts
    the real interpreter as a child.
    """
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        pass


def _last_line(log_path: Path, offset: int) -> str:
    """Return the last non-empty line the attempt wrote to its log, if any."""
    try:
        with log_path.open("rb") as handle:
            handle.seek(offset)
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][-_ERROR_TAIL_CHARS:] if lines else ""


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
) -> AttemptResult:
    """Execute one attempt of ``task`` and wait for it to finish.

    The attempt ends when the process exits, when ``task.timeout`` elapses
    (the process tree is killed) or when ``cancel`` is set.
    """
    started = time.monotonic()
    payload_path = work_dir / f"{task.id}.payload.json"
    result_path = work_dir / f"{task.id}.result.json"
    use_shell = False

    if task.python is not None:
        payload = {"target": task.python, "args": task.args, "context": context, "sys_path": sys_path}
        try:
            payload_path.write_text(json.dumps(payload, default=str), encoding="utf-8")
        except (TypeError, ValueError) as exc:
            return AttemptResult(ok=False, error=f"arguments are not JSON-serialisable: {exc}")
        result_path.unlink(missing_ok=True)
        command: str | list[str] = [sys.executable, "-m", "flowrunner.pyrunner", str(payload_path), str(result_path)]
    elif isinstance(task.shell, str):
        command, use_shell = task.shell, True
    else:
        command = list(task.shell or ())

    popen_kwargs: dict[str, Any] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True  # own process group, so the whole tree can be killed

    with log_path.open("ab") as log_file:
        log_file.write(f"--- attempt {attempt} ---\n".encode())
        log_file.flush()
        offset = log_file.tell()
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
        except OSError as exc:
            payload_path.unlink(missing_ok=True)
            return AttemptResult(ok=False, error=f"could not start process: {exc}", duration=time.monotonic() - started)

        deadline = started + task.timeout if task.timeout is not None else None
        result = AttemptResult(ok=False)
        while True:
            try:
                result.exit_code = process.wait(timeout=_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                pass
            if cancel.is_set():
                kill_process_tree(process)
                result.cancelled = True
                result.error = "cancelled"
                break
            if deadline is not None and time.monotonic() >= deadline:
                kill_process_tree(process)
                result.timed_out = True
                result.error = f"timed out after {task.timeout:g}s"
                break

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
