"""Run a single attempt of a task as a child process.

Both step kinds end up as a subprocess: shell steps directly, Python steps via
:mod:`flowrunner.pyrunner`. Output (stdout and stderr) is streamed straight
into a per-task log file, which avoids pipe-buffer deadlocks and keeps memory
use flat for chatty tasks.

A shell step with ``capture`` writes its standard output to a file of its own,
which is read when the step has ended with one of its ``ok_exit_codes``. A step with ``background: true`` is a
helper process: :func:`start_helper` returns as soon as it can be used and
leaves it running; whoever started it stops it with :func:`stop_process_tree`.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from flowrunner.logs import attempt_header, task_file_stem
from flowrunner.models import Capture, Ready, Task

_POLL_SECONDS = 0.1
#: Seconds a task gets to finish after SIGTERM before it is killed (``grace_period``).
DEFAULT_GRACE_PERIOD = 5.0
_GROUP_POLL_SECONDS = 0.05
_PYRUNNER = str(Path(__file__).with_name("pyrunner.py"))
_ERROR_TAIL_CHARS = 300
_ERROR_TAIL_BYTES = 64 * 1024
#: Largest standard output that ``capture`` turns into a task output.
CAPTURE_LIMIT_BYTES = 16 * 1024 * 1024
#: A helper without a ``ready`` check has to survive this long to count as started.
_SETTLE_SECONDS = 0.3
_CONNECT_TIMEOUT = 0.5
_READY_LOG_BYTES = 1024 * 1024
#: Seconds one request of ``ready: {http: ...}`` may take before the next one is made.
_HTTP_TIMEOUT = 2.0
#: Asks the address as written: no proxy from the environment, which would not reach a loopback address.
_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))

#: What cmd.exe does not take as plain text in an argument of a batch file.
_BATCH_SPECIAL = re.compile(r'[\r\n&|<>^%"]')
#: Names that cmd.exe replaces between two ``%`` although they may not be in the environment of the task.
_CMD_VARIABLES = frozenset((
    "CD", "CMDCMDLINE", "CMDEXTVERSION", "COMSPEC", "DATE", "ERRORLEVEL", "HIGHESTNUMANODENUMBER", "PATH", "PATHEXT",
    "PROMPT", "RANDOM", "TIME",
))

#: Why a ``shell`` string with more than one line is refused on Windows, and what to write instead.
MULTI_LINE_SHELL = (
    "'shell' has more than one line, and cmd.exe on Windows runs only the first one. Put the commands on one line"
    " with '&&' between them ('shell: >' folds lines into one), make them separate tasks, or write one command as a list"
)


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


def _last_line(log_path: Path, offset: int, end: int | None = None) -> str:
    """Return the last non-empty line the attempt wrote to its log, if any.

    ``end`` is where to stop reading: the log of a step with ``capture`` has a
    copy of its standard output after that point, which is data, not a reason.
    """
    try:
        with log_path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            if end is not None:
                size = min(size, end)
            start = max(offset, size - _ERROR_TAIL_BYTES)  # a chatty task may have written gigabytes
            handle.seek(start)
            text = handle.read(max(0, size - start)).decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][-_ERROR_TAIL_CHARS:] if lines else ""


def _open_log(path: Path) -> BinaryIO:
    """Open the log of a task for a new attempt, out of reach of what an earlier attempt left running.

    On Windows a process that outlives its attempt is not stopped, and it goes
    on writing at its own position in the file: over the header and the lines
    of the next attempt. So it keeps the old file, which has to be opened in a
    way that allows others to rename it. A handle that can only append would be
    simpler, but the programs of Git Bash write nothing at all to one. Elsewhere
    these processes are stopped with the attempt.
    """
    if sys.platform != "win32":
        return path.open("a+b")
    import _winapi
    import msvcrt

    _leave_log_behind(path)
    share_all, open_always = 7, 4  # names that _winapi does not have
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, share_all, _winapi.NULL,
                                open_always, 0, _winapi.NULL)
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_APPEND), "a+b")


def _leave_log_behind(path: Path) -> None:
    """Replace a log that another process still has open by a copy of it. Only on Windows."""
    if sys.platform != "win32":
        return
    import _winapi

    try:  # shared with nobody, so this fails when anybody has the file open
        _winapi.CloseHandle(_winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, _winapi.NULL,
                                               _winapi.OPEN_EXISTING, 0, _winapi.NULL))
        return
    except OSError as exc:
        if exc.winerror != 32:  # a sharing violation
            return
    copy, old = path.with_name(f"{path.name}.new"), path.with_name(f"{path.name}.old")
    try:
        shutil.copyfile(path, copy)
        os.replace(path, old)
        try:
            os.replace(copy, path)
        except OSError:
            os.replace(old, path)
            raise
        old.unlink()
    except OSError:  # somebody reads the log with a program that does not let go of it: use the file as it is
        copy.unlink(missing_ok=True)


def _start_section(log_file: BinaryIO, attempt: int, resume: int) -> int:
    """Write the header that separates attempts and return the offset after it."""
    if log_file.seek(0, os.SEEK_END) > 0:
        log_file.seek(-1, os.SEEK_END)
        if log_file.read(1) != b"\n":  # the previous attempt ended in the middle of a line
            log_file.write(b"\n")
    log_file.write(attempt_header(attempt, resume).encode() + b"\n")
    log_file.flush()
    return log_file.tell()


def capture_path(work_dir: Path, task_id: str) -> Path:
    """Return where the standard output of a step with ``capture`` is kept."""
    return work_dir / f"{task_file_stem(task_id)}.stdout"


def _new_capture(final: Path) -> tuple[Path, BinaryIO]:
    """Return a new, empty file for the standard output of one attempt, and its path.

    It is never the file of an earlier attempt: a process that one left behind
    may still write there.
    """
    with contextlib.suppress(OSError):
        final.unlink()
    number = 0
    while True:
        number += 1
        path = final.with_name(f"{final.name}.{number}")
        with contextlib.suppress(OSError):  # there is none, or it is still open, on Windows
            path.unlink()
        with contextlib.suppress(FileExistsError):
            return path, path.open("xb")


def _keep_capture(path: Path, final: Path) -> None:
    """Give the captured standard output of an attempt that has ended its documented name."""
    try:
        try:
            os.replace(path, final)
        except OSError:  # a process that the step left behind has it open, on Windows
            shutil.copyfile(path, final)
            path.unlink(missing_ok=True)
    except OSError:
        pass  # the output was read from `path`; this file is for people


def _not_a_number(text: str) -> Any:
    raise ValueError(f"{text} is not valid JSON")


def read_capture(path: Path, mode: str) -> tuple[Any, str | None]:
    """Turn captured standard output into a task output. Return ``(output, error)``."""
    try:
        size = path.stat().st_size
        if size > CAPTURE_LIMIT_BYTES:
            return None, (f"captured standard output is too large: {size} bytes"
                          f" (the limit is {CAPTURE_LIMIT_BYTES}); write it to a file instead")
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"could not read captured standard output: {exc.strerror or exc}"
    if mode == Capture.TEXT:
        # "\r\n" is what a program in text mode writes on Windows.
        return raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").rstrip("\n"), None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return None, f"standard output is not valid UTF-8: {exc}"
    if not text.strip():
        return None, "standard output is empty, expected JSON (capture: json)"
    try:
        # NaN and Infinity are not JSON, and a later reader may refuse them.
        return json.loads(text, parse_constant=_not_a_number), None
    except (ValueError, RecursionError) as exc:
        return None, f"standard output is not valid JSON (capture: json): {exc}"


def _append_capture(log_file: BinaryIO, path: Path) -> None:
    """Copy captured standard output to the end of the task's log, after what stderr wrote."""
    try:
        with path.open("rb") as source:
            if log_file.seek(0, os.SEEK_END) > 0:
                log_file.seek(-1, os.SEEK_END)
                if log_file.read(1) != b"\n":
                    log_file.write(b"\n")
            shutil.copyfileobj(source, log_file)
            log_file.flush()
    except OSError:
        pass  # the log is for people; the captured file is what counts


def missing_files(task: Task, cwd: Path) -> list[str]:
    """Return the ``produces`` entries of ``task`` that are not files now."""
    return [path for path in task.produces if not (cwd / path).is_file()]


def command_lines(command: str) -> list[str]:
    """Return the lines of a ``shell`` string that are not blank."""
    return [line for line in re.split(r"[\r\n]+", command) if line.strip()]


def _as_windows_needs_it(
    task: Task, command: str | list[str], env: dict[str, str], cwd: Path
) -> str | list[str]:
    """Return ``command`` so that it means on Windows what it means elsewhere. Other systems: unchanged.

    cmd.exe stops reading at the first line break, even when nothing came
    before it. And Windows looks for the program of a list with the working
    directory and the ``PATH`` of flowrunner itself, not with those of the task,
    and before the ``PATH`` in the folder of the Python that runs flowrunner.
    Raises ``ValueError`` for a string with more than one line, and for a batch
    file when cmd.exe would read its path or a value as something else.
    """
    if os.name != "nt":
        return command
    if isinstance(command, str):
        lines = command_lines(command)
        if len(lines) > 1:
            raise ValueError(MULTI_LINE_SHELL)
        return lines[0] if lines else command
    program = _find_program(command[0], env, cwd)
    # Windows also starts "tool.cmd " and "tool.cmd\." as the batch file tool.cmd.
    if program.rstrip(" ./\\").lower().endswith((".cmd", ".bat")):
        return _batch_command_line(task, program, command[1:], env)
    return [program, *command[1:]]


def _batch_command_line(task: Task, program: str, arguments: list[str], env: dict[str, str]) -> str:
    """Return the command line that starts a batch file. Raises ``ValueError`` when none is safe.

    Windows starts a ``.cmd`` or ``.bat`` file through cmd.exe, which reads the
    whole line as a command. ``subprocess`` puts the path in quotes only when it
    has a space in it, and without them ``C:\\R&D\\tool.cmd`` is two commands.
    Between quotes cmd.exe takes everything as it is that a path can have, apart
    from ``%NAME%``: that is replaced by the value of the variable, and there is
    no way to write it that is not.
    """
    if os.path.splitdrive(program)[0]:
        program = os.path.abspath(program)
    if re.search(r'[\r\n"]', program):  # not possible in a path, and the end of the quotes
        raise ValueError(f"task '{task.id}': the path of the batch file in 'shell' has a quote or a line break")
    variables = _CMD_VARIABLES.union(name.upper() for name in env)
    for name in program.split("%")[1:-1]:
        if name.upper() in variables:
            raise ValueError(
                f"task '{task.id}': the path of the batch file in 'shell' has %{name}% in it, and cmd.exe would put the"
                " value of that variable there. Rename the folder, or start the real .exe or python instead"
            )
    _check_batch_arguments(task, task.filled_in.get(0, os.path.basename(program)), arguments)
    return " ".join((f'"{program}"', subprocess.list2cmdline(arguments))).rstrip()


def _check_batch_arguments(task: Task, name: str, arguments: list[str]) -> None:
    """Refuse values that a batch file would read as commands. Raises ``ValueError``.

    cmd.exe reads the arguments as part of a command line, and again wherever
    the file uses ``%~1``. No quoting is safe for both, so nothing is started.
    Only items that a value was filled into are looked at: the rest was written
    by the author.
    """
    for index, as_written in task.filled_in.items():
        if index == 0:
            continue  # the program: see _batch_command_line
        value = arguments[index - 1]
        if _BATCH_SPECIAL.search(value) or ")" in value:  # a ")" ends a block of the batch file
            raise ValueError(
                f"task '{task.id}': the value of {as_written} in 'shell' has a line break or one of"
                f" & | < > ^ % \" ), and {name} is a batch file: cmd.exe could run a"
                " part of the value as a command. Start the real .exe or python instead"
            )


def _find_program(program: str, env: dict[str, str], cwd: Path) -> str:
    """Return the path of a program on Windows, or ``program`` when Windows itself has to look for it."""
    if os.path.splitdrive(program)[0]:
        return program
    if "/" in program or "\\" in program:
        return os.path.abspath(os.path.join(cwd, program))
    path = ""
    for name, value in env.items():  # `Path` and `PATH` are one variable on Windows; the last one counts
        if name.upper() == "PATH":
            path = value
    file_name = program if os.path.splitext(program)[1] else f"{program}.exe"
    for folder in path.split(os.pathsep):
        folder = folder.strip('"')
        found = os.path.abspath(os.path.join(cwd, folder, file_name))
        # An empty file is one of the aliases of the Microsoft Store, which may only open the store.
        if folder and os.path.isfile(found) and os.path.getsize(found) > 0:
            return found
    return program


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
    stdout_path: Path | None = None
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

    with _open_log(log_path) as log_file:
        offset = _start_section(log_file, attempt, resume)
        stdout_file: BinaryIO | None = None
        try:
            if task.capture is not None:
                stdout_path, stdout_file = _new_capture(capture_path(work_dir, task.id))
            process = subprocess.Popen(
                _as_windows_needs_it(task, command, env, cwd),
                shell=use_shell,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file if stdout_file is None else stdout_file,
                stderr=subprocess.STDOUT if stdout_file is None else log_file,
                **popen_kwargs,
            )
        except (OSError, ValueError) as exc:  # ValueError: see _as_windows_needs_it; also a null byte
            payload_path.unlink(missing_ok=True)
            if stdout_file is not None and stdout_path is not None:
                stdout_file.close()
                with contextlib.suppress(OSError):
                    stdout_path.unlink()
            return AttemptResult(ok=False, error=f"could not start process: {exc}", duration=time.monotonic() - started)
        finally:
            if stdout_file is not None:
                stdout_file.close()  # the child has its own handle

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
        stderr_end: int | None = None
        if stdout_path is not None:
            stderr_end = log_file.seek(0, os.SEEK_END)
            _append_capture(log_file, stdout_path)

    result.duration = time.monotonic() - started
    try:
        if result.timed_out or result.cancelled:
            return result
        if result.exit_code not in (task.ok_exit_codes if task.python is None else (0,)):
            if result.exit_code == 0:
                listed = ", ".join(map(str, task.ok_exit_codes))
                result.error = f"exit code 0, which is not in 'ok_exit_codes' ({listed})"
                return result
            detail = _last_line(log_path, offset, stderr_end)
            result.error = f"exit code {result.exit_code}" + (f": {detail}" if detail else "")
            if stdout_path is not None:
                # The last line of the log is the end of the captured output: no reason for anything.
                result.error += " (standard output was not read; see the task's log)"
            return result
        if task.python is not None:
            try:
                result.output = json.loads(result_path.read_text(encoding="utf-8"))["output"]
            except (OSError, ValueError, KeyError) as exc:
                result.error = f"could not read step result: {exc}"
                return result
        if stdout_path is not None and task.capture is not None:
            result.output, result.error = read_capture(stdout_path, task.capture)
            if result.error is not None:
                result.output = None
                return result
        missing = missing_files(task, cwd)
        if missing:
            result.output = None
            result.error = f"expected output file is missing: {', '.join(missing)}"
            return result
        result.ok = True
        return result
    finally:
        payload_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
        if stdout_path is not None:
            _keep_capture(stdout_path, capture_path(work_dir, task.id))


def _answers(url: str) -> bool:
    """Make one GET request. Return whether the answer, after redirects, has a 2xx status."""
    try:
        with _HTTP.open(url, timeout=_HTTP_TIMEOUT) as response:
            return 200 <= int(response.status) < 300
    except (OSError, ValueError, http.client.HTTPException):  # URLError and HTTPError are OSErrors
        return False


def _connects(host: str, port: int) -> bool:
    """Return whether something accepts a TCP connection there right now."""
    try:
        with socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT):
            return True
    except (OSError, ValueError, OverflowError):
        return False


def _taken(ready: Ready | None) -> str | None:
    """Say what already passes the ``port`` or ``http`` check of a helper that is not started yet.

    Whatever answers now is another program, such as a server left over from a
    killed run. The check would take it for the helper, and the tasks would
    talk to it.
    """
    if ready is None:
        return None
    if ready.port is not None and _connects(ready.host, int(ready.port)):
        return f"port {ready.port} on {ready.host} is already in use"
    if ready.http is not None:
        address = urllib.parse.urlsplit(ready.http)
        port = address.port or (443 if address.scheme.lower() == "https" else 80)
        # A plain connection first: a refused one is noticed sooner that way on Windows.
        if _connects(address.hostname or "", port) and _answers(ready.http):
            return f"GET {ready.http} is already answered with a 2xx status"
    return None


def _file_state(ready: Ready | None, cwd: Path) -> tuple[int, int, int] | None:
    """Return what changes when the file of ``ready: {file: ...}`` is written, or None without a file."""
    if ready is None or ready.file is None:
        return None
    try:
        found = (cwd / ready.file).stat()
    except (OSError, ValueError):
        return None
    return found.st_mtime_ns, found.st_size, found.st_ino


def _is_ready(ready: Ready | None, cwd: Path, log_path: Path, offset: int, started: float,
              old_file: tuple[int, int, int] | None) -> tuple[bool, Any]:
    """Check once whether a helper can be used. Return ``(ready, output)``.

    ``old_file`` is the :func:`_file_state` from before the helper was started.
    """
    if ready is None or (ready.port is None and ready.file is None and ready.log is None and ready.http is None):
        return time.monotonic() - started >= _SETTLE_SECONDS, None
    if ready.http is not None:
        return _answers(ready.http), None
    if ready.port is not None:
        return _connects(ready.host, int(ready.port)), None
    if ready.file is not None:
        return _file_state(ready, cwd) not in (None, old_file), None
    try:
        with log_path.open("rb") as handle:
            handle.seek(offset)
            text = handle.read(_READY_LOG_BYTES).decode("utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return False, None
    match = re.search(ready.log or "", text)
    if match is None:
        return False, None
    return True, (match.groupdict() or None)


def start_helper(
    task: Task,
    *,
    env: dict[str, str],
    cwd: Path,
    log_path: Path,
    attempt: int,
    cancel: threading.Event,
    resume: int = 0,
) -> tuple[AttemptResult, subprocess.Popen[bytes] | None]:
    """Start the helper process of a ``background`` task and wait until it can be used.

    Returns the outcome and, when it is ok, the running process. The caller
    owns that process from then on and has to end it with
    :func:`stop_process_tree`. In every other case the process is gone when
    this returns: it ended by itself, did not become ready within
    ``ready.timeout`` seconds, or the run was cancelled. It is not started at
    all when another program already answers where the helper is expected.
    """
    grace = DEFAULT_GRACE_PERIOD if task.grace_period is None else task.grace_period
    ready = task.ready
    started = time.monotonic()
    command: str | list[str] = task.shell if isinstance(task.shell, str) else list(task.shell or ())
    popen_kwargs: dict[str, Any] = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True  # own process group, so the whole tree can be stopped

    with _open_log(log_path) as log_file:
        offset = _start_section(log_file, attempt, resume)
        taken = _taken(ready)
        if taken is not None:
            return AttemptResult(ok=False, error=f"helper process was not started: {taken} by another program",
                                 duration=time.monotonic() - started), None
        # A file from an earlier run says nothing about this helper. It is not
        # removed: it may be somebody's data, named by mistake.
        old_file = _file_state(ready, cwd)
        started = time.monotonic()  # the time to become ready counts from here
        try:
            process = subprocess.Popen(
                _as_windows_needs_it(task, command, env, cwd),
                shell=isinstance(command, str),
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )
        except (OSError, ValueError) as exc:
            return AttemptResult(ok=False, error=f"could not start process: {exc}",
                                 duration=time.monotonic() - started), None
    # The log is closed here; the helper writes to it through its own handle.

    result = AttemptResult(ok=False)
    deadline = started + (ready.timeout if ready is not None else Ready.timeout)
    waiting_for = ready.describe() if ready is not None else Ready().describe()
    try:
        while True:
            exit_code = process.poll()
            if exit_code is not None:
                result.exit_code = exit_code
                detail = _last_line(log_path, offset)
                result.error = (f"helper process ended before it was ready (exit code {exit_code})"
                                + (f": {detail}" if detail else ""))
                break
            is_ready, output = _is_ready(ready, cwd, log_path, offset, started, old_file)
            if is_ready:
                result.ok = True
                result.output = output
                break
            if cancel.is_set():
                result.cancelled = True
                result.error = "cancelled"
                break
            if time.monotonic() >= deadline:
                result.timed_out = True
                if old_file is not None and _file_state(ready, cwd) == old_file:
                    waiting_for += "; that file was there before the helper started, and the helper has not written it"
                result.error = f"helper process was not ready after {deadline - started:g}s (waiting for {waiting_for})"
                break
            time.sleep(_POLL_SECONDS)
    finally:
        if not result.ok:
            stop_process_tree(process, grace)
    result.duration = time.monotonic() - started
    return (result, process) if result.ok else (result, None)
