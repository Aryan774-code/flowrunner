"""SQLite persistence for runs and task states.

Only the standard library is used. One connection is shared between the
scheduler thread and the worker threads and guarded by a lock; every statement
commits immediately so that a crash never loses a recorded state change. That
durability is what makes ``flowrunner resume`` possible.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flowrunner.dag import topological_order
from flowrunner.errors import FlowrunnerError, RunNotFoundError
from flowrunner.models import Status, TriggerRule, Workflow

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    workflow_name TEXT NOT NULL,
    workflow_path TEXT,
    workflow_hash TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL,
    params        TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT,
    resumes       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS task_runs (
    run_id      TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    task_id     TEXT NOT NULL,
    position    INTEGER NOT NULL,
    status      TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    exit_code   INTEGER,
    error       TEXT,
    output      TEXT,
    started_at  TEXT,
    finished_at TEXT,
    duration    REAL,
    PRIMARY KEY (run_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at);
"""

#: Stored as SQLite's ``user_version``. Raise it when the tables change.
SCHEMA_VERSION = 1
#: How long a statement waits for another process that is writing.
BUSY_TIMEOUT_SECONDS = 30.0

_RUN_COLUMNS = {"status", "params", "started_at", "finished_at", "resumes", "workflow_hash", "workflow_path"}
_TASK_COLUMNS = {"status", "attempts", "exit_code", "error", "output", "started_at", "finished_at", "duration"}


def utc_now() -> str:
    """Return the current UTC time as an ISO 8601 string with milliseconds."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class RunRecord:
    """One row of the ``runs`` table."""

    id: str
    workflow_name: str
    workflow_path: str | None
    workflow_hash: str
    status: str
    params: dict[str, Any]
    created_at: str
    started_at: str | None
    finished_at: str | None
    resumes: int


@dataclass(frozen=True)
class TaskRecord:
    """One row of the ``task_runs`` table."""

    run_id: str
    task_id: str
    position: int
    status: str
    attempts: int
    exit_code: int | None
    error: str | None
    output: Any
    started_at: str | None
    finished_at: str | None
    duration: float | None


def tasks_to_rerun(workflow: Workflow, previous: dict[str, str]) -> set[str]:
    """Return the tasks a resume has to run or evaluate again.

    ``previous`` maps task ids to their stored status. A task that succeeded is
    kept, with two exceptions that only arise from ``always`` and
    ``on_failure`` tasks, which can succeed below a failure:

    * such a task is decided again when anything it needs is decided again, so
      that a clean-up follows the repeated work;
    * a task is repeated when one it needs had succeeded but is repeated.
    """
    rerun: set[str] = set()
    for task_id in topological_order(workflow.graph):
        task = workflow.tasks[task_id]
        repeated = [need for need in task.needs if need in rerun]
        if (
            previous.get(task_id) != Status.SUCCESS
            or (repeated and task.trigger != TriggerRule.ALL_SUCCESS)
            or any(previous.get(need) == Status.SUCCESS for need in repeated)
        ):
            rerun.add(task_id)
    return rerun


class Store:
    """Thread-safe access to the flowrunner state database."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None,
                                     timeout=BUSY_TIMEOUT_SECONDS)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_SECONDS * 1000)}")
            self._conn.execute("PRAGMA foreign_keys = ON")
            version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise FlowrunnerError(
                    f"state database {self.path} was written by a newer flowrunner"
                    f" (schema {version}, this version reads up to {SCHEMA_VERSION}); upgrade flowrunner"
                )
            # WAL lets `status` read while a run writes. Where it is not available
            # (some network file systems) SQLite keeps the previous mode.
            self.journal_mode = self._use_wal()
            self._conn.executescript(_SCHEMA)
            if version < SCHEMA_VERSION:  # new, or created before versions were stored
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except BaseException:  # e.g. the file is not a database
            self._conn.close()
            raise

    def _use_wal(self) -> str:
        """Switch to the write-ahead log and return the journal mode in use.

        When several processes open a new database at once, SQLite answers this
        statement with "database is locked" without the busy timeout, so the
        waiting is done here.
        """
        deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
        while True:
            try:
                return str(self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            except sqlite3.OperationalError as exc:
                # The low byte is the primary code; the others tell kinds of "busy" apart.
                if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
            time.sleep(0.02)

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- runs --------------------------------------------------------------

    def create_run(self, run_id: str, workflow: Workflow, params: dict[str, Any]) -> None:
        """Insert a run and one pending row per task, atomically."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    "INSERT INTO runs (id, workflow_name, workflow_path, workflow_hash, status, params, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        workflow.name,
                        str(workflow.path) if workflow.path else None,
                        workflow.source_hash,
                        Status.PENDING,
                        json.dumps(params, default=str),
                        utc_now(),
                    ),
                )
                self._conn.executemany(
                    "INSERT INTO task_runs (run_id, task_id, position, status) VALUES (?, ?, ?, ?)",
                    [(run_id, task_id, index, Status.PENDING) for index, task_id in enumerate(workflow.tasks)],
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def get_run(self, run_id: str) -> RunRecord:
        """Return a run by exact id or by unique id prefix."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None and run_id:
                escaped = run_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                rows = self._conn.execute(
                    "SELECT * FROM runs WHERE id LIKE ? ESCAPE '\\' ORDER BY id LIMIT 2", (escaped + "%",)
                ).fetchall()
                if len(rows) > 1:
                    raise FlowrunnerError(f"run id prefix '{run_id}' is ambiguous")
                row = rows[0] if rows else None
        if row is None:
            raise RunNotFoundError(f"no run found with id '{run_id}'")
        return _run_from_row(row)

    def list_runs(self, limit: int | None = 20) -> list[RunRecord]:
        """Return the most recent runs, newest first (all of them with ``limit=None``)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC, id DESC LIMIT ?", (-1 if limit is None else limit,)
            ).fetchall()
        return [_run_from_row(row) for row in rows]

    def delete_run(self, run_id: str) -> None:
        """Remove a run and, through the foreign key, its task rows."""
        with self._lock:
            self._conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def update_run(self, run_id: str, **fields: Any) -> None:
        """Update columns of a run. ``params`` is JSON-encoded automatically."""
        if "params" in fields:
            fields["params"] = json.dumps(fields["params"], default=str)
        self._update("runs", _RUN_COLUMNS, fields, "id = ?", (run_id,))

    # -- tasks -------------------------------------------------------------

    def get_tasks(self, run_id: str) -> list[TaskRecord]:
        """Return the task rows of a run in workflow order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_runs WHERE run_id = ? ORDER BY position", (run_id,)
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def update_task(self, run_id: str, task_id: str, **fields: Any) -> None:
        """Update columns of one task row. ``output`` is JSON-encoded automatically."""
        if "output" in fields:
            fields["output"] = None if fields["output"] is None else json.dumps(fields["output"])
        self._update("task_runs", _TASK_COLUMNS, fields, "run_id = ? AND task_id = ?", (run_id, task_id))

    def prepare_resume(self, run_id: str, workflow: Workflow) -> list[str]:
        """Reset every unfinished task of a run to pending and return their ids.

        Successful tasks keep their state and output, except for clean-up tasks
        whose dependencies run again (see :func:`tasks_to_rerun`). Skipped tasks
        are reset too, because their ``when`` condition may evaluate differently now.
        Rows are also re-synchronised with the workflow file in case tasks were
        added or removed since the run was created.
        """
        with self._lock:
            # IMMEDIATE: this reads before it writes, and SQLite refuses to wait
            # for another writer when a read transaction is upgraded.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = {
                    row["task_id"]: row["status"]
                    for row in self._conn.execute(
                        "SELECT task_id, status FROM task_runs WHERE run_id = ?", (run_id,)
                    )
                }
                for stale in set(existing) - set(workflow.tasks):
                    self._conn.execute(
                        "DELETE FROM task_runs WHERE run_id = ? AND task_id = ?", (run_id, stale)
                    )
                rerun = tasks_to_rerun(workflow, existing)
                reset: list[str] = []
                for position, task_id in enumerate(workflow.tasks):
                    if task_id not in existing:
                        self._conn.execute(
                            "INSERT INTO task_runs (run_id, task_id, position, status) VALUES (?, ?, ?, ?)",
                            (run_id, task_id, position, Status.PENDING),
                        )
                        reset.append(task_id)
                    elif task_id not in rerun:
                        self._conn.execute(
                            "UPDATE task_runs SET position = ? WHERE run_id = ? AND task_id = ?",
                            (position, run_id, task_id),
                        )
                    else:
                        self._conn.execute(
                            "UPDATE task_runs SET position = ?, status = ?, attempts = 0, exit_code = NULL,"
                            " error = NULL, output = NULL, started_at = NULL, finished_at = NULL, duration = NULL"
                            " WHERE run_id = ? AND task_id = ?",
                            (position, Status.PENDING, run_id, task_id),
                        )
                        reset.append(task_id)
                self._conn.execute(
                    "UPDATE runs SET resumes = resumes + 1, workflow_hash = ?, finished_at = NULL WHERE id = ?",
                    (workflow.source_hash, run_id),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return reset

    # -- helpers -----------------------------------------------------------

    def _update(self, table: str, allowed: set[str], fields: dict[str, Any], where: str, key: tuple[Any, ...]) -> None:
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown column(s) for {table}: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{column} = ?" for column in fields)
        with self._lock:
            self._conn.execute(f"UPDATE {table} SET {assignments} WHERE {where}", (*fields.values(), *key))


def _run_from_row(row: sqlite3.Row) -> RunRecord:
    return RunRecord(
        id=row["id"],
        workflow_name=row["workflow_name"],
        workflow_path=row["workflow_path"],
        workflow_hash=row["workflow_hash"],
        status=row["status"],
        params=json.loads(row["params"] or "{}"),
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        resumes=row["resumes"],
    )


def _task_from_row(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        run_id=row["run_id"],
        task_id=row["task_id"],
        position=row["position"],
        status=row["status"],
        attempts=row["attempts"],
        exit_code=row["exit_code"],
        error=row["error"],
        output=json.loads(row["output"]) if row["output"] is not None else None,
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        duration=row["duration"],
    )
