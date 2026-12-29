"""Structured event logging for runs.

Every state change is written twice:

* as one JSON object per line to ``<state>/runs/<run-id>/events.jsonl`` - easy
  to ship to a log pipeline or query with ``jq``;
* as a short human-readable line to the console (optional).

The log is written from several worker threads, so writes are serialised.

The raw output of the tasks lives next to it in ``<task>.log``. One file holds
every attempt, each introduced by a header line; the functions at the end of
this module write and read that layout.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO


class EventLog:
    """Append-only JSON-lines event log with an optional console mirror."""

    def __init__(self, path: Path | None, run_id: str, console: TextIO | None = None) -> None:
        self.path = path
        self.run_id = run_id
        self._console = console
        self._lock = threading.Lock()
        self._file: TextIO | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            torn = _ends_inside_a_line(path)
            # newline="\n": one event per "\n"-terminated line on every platform.
            self._file = path.open("a", encoding="utf-8", newline="\n")
            if torn:  # a runner that was killed while writing left half a line behind
                self._file.write("\n")
                self._file.flush()

    def emit(self, event: str, message: str, *, task: str | None = None, level: str = "info", **fields: Any) -> None:
        """Record one event.

        ``event`` is a stable machine-readable name (``task_succeeded``),
        ``message`` the human-readable text, and ``fields`` any extra data to
        include in the JSON record.
        """
        now = datetime.now(timezone.utc)
        record: dict[str, Any] = {
            "ts": now.isoformat(timespec="milliseconds"),
            "level": level,
            "run_id": self.run_id,
            "event": event,
        }
        if task is not None:
            record["task"] = task
        record["message"] = message
        record.update(fields)
        with self._lock:
            if self._file is not None:
                self._file.write(json.dumps(record, default=str) + "\n")
                self._file.flush()
            if self._console is not None:
                stamp = now.astimezone().strftime("%H:%M:%S")
                subject = task if task is not None else "run"
                marker = "" if level == "info" else f"{level.upper()}: "
                self._print(f"[{stamp}] {subject:<18} {marker}{message}")

    def _print(self, line: str) -> None:
        """Mirror a line to the console. A console problem must not end the run."""
        assert self._console is not None
        try:
            try:
                print(line, file=self._console, flush=True)
            except UnicodeEncodeError:
                encoding = self._console.encoding or "ascii"
                print(line.encode(encoding, "replace").decode(encoding), file=self._console, flush=True)
        except (OSError, ValueError):  # the reader went away (`| head`) or the stream was closed
            self._console = None

    def close(self) -> None:
        """Flush and close the log file."""
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None

    def __enter__(self) -> "EventLog":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _ends_inside_a_line(path: Path) -> bool:
    """Return True when the file has content that does not end with a line break."""
    try:
        with path.open("rb") as handle:
            if handle.seek(0, os.SEEK_END) == 0:
                return False
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except OSError:
        return False


def read_events(path: Path) -> list[dict[str, Any]]:
    """Load every event from a JSON-lines log file.

    A line that is not a JSON object is left out. The only way one comes about
    is a runner that was killed while it wrote the line.
    """
    events: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


_ATTEMPT_HEADER = re.compile(rb"--- attempt (\d+)(?: \(resume (\d+)\))? ---\r?\n?")


@dataclass(frozen=True)
class AttemptSection:
    """The part of a task log that belongs to one attempt, as byte offsets."""

    attempt: int
    resume: int
    start: int
    end: int


def attempt_header(attempt: int, resume: int = 0) -> str:
    """Return the line that introduces an attempt in a task log.

    Attempts are counted from 1 again after every resume, so the header names
    the resume as well to keep the sections apart.
    """
    return f"--- attempt {attempt}" + (f" (resume {resume})" if resume else "") + " ---"


#: File names Windows reserves for devices, with any extension: `nul.log` is the device NUL there.
_WINDOWS_DEVICES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{number}" for number in range(10)}
    | {f"lpt{number}" for number in range(10)}
)


def task_file_stem(task_id: str) -> str:
    """Return the file name (without extension) used for a task's files.

    It is the task id, except for ids that are device names on Windows
    (``nul``, ``con``, ``aux``, ``com1``, ...), which get a leading ``~``. That
    character cannot occur in a task id, so no two tasks share a name. It is
    done on every platform, so a state directory looks the same everywhere.
    """
    return "~" + task_id if task_id.lower() in _WINDOWS_DEVICES else task_id


def task_log_path(run_dir: Path, task_id: str) -> Path:
    """Return where the output of a task is stored."""
    return run_dir / f"{task_file_stem(task_id)}.log"


def attempt_sections(path: Path) -> list[AttemptSection]:
    """Locate every attempt in a task log, oldest first."""
    headers: list[tuple[int, int, int]] = []
    offset = 0
    with path.open("rb") as handle:
        for line in handle:
            match = _ATTEMPT_HEADER.fullmatch(line)
            if match:
                headers.append((int(match.group(1)), int(match.group(2) or 0), offset))
            offset += len(line)
    ends = [start for _, _, start in headers[1:]] + [offset]
    return [AttemptSection(attempt, resume, start, end) for (attempt, resume, start), end in zip(headers, ends)]


def read_log(path: Path, section: AttemptSection | None = None) -> Iterator[str]:
    """Yield the lines of a task log, or of one attempt, without line endings.

    Bytes that are not valid UTF-8 are replaced; a shell step may print anything.
    """
    with path.open("rb") as handle:
        position = 0
        if section is not None:
            position = handle.seek(section.start)
        for line in handle:
            if section is not None and position >= section.end:
                break
            position += len(line)
            yield line.decode("utf-8", errors="replace").rstrip("\r\n")
