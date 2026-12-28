"""Structured event logging for runs.

Every state change is written twice:

* as one JSON object per line to ``<state>/runs/<run-id>/events.jsonl`` - easy
  to ship to a log pipeline or query with ``jq``;
* as a short human-readable line to the console (optional).

The log is written from several worker threads, so writes are serialised.
"""

from __future__ import annotations

import json
import threading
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
            self._file = path.open("a", encoding="utf-8")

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
                print(f"[{stamp}] {subject:<18} {marker}{message}", file=self._console, flush=True)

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


def read_events(path: Path) -> list[dict[str, Any]]:
    """Load every event from a JSON-lines log file."""
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
