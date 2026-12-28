"""Immutable data model for workflows and tasks."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class Status:
    """String constants for task and run states (stored verbatim in SQLite)."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    UPSTREAM_FAILED = "upstream_failed"

    #: States that let downstream tasks proceed.
    SATISFIED = frozenset({SUCCESS, SKIPPED})
    #: States that block downstream tasks.
    BLOCKING = frozenset({FAILED, UPSTREAM_FAILED})


@dataclass(frozen=True)
class RetryPolicy:
    """How often and how patiently a failing task is retried.

    ``retries`` is the number of *extra* attempts after the first one. The wait
    before attempt ``n`` (n >= 2) is ``delay * backoff ** (n - 2)``, capped at
    ``max_delay``.
    """

    retries: int = 0
    delay: float = 1.0
    backoff: float = 2.0
    max_delay: float = 60.0

    @property
    def max_attempts(self) -> int:
        """Total number of attempts including the first."""
        return self.retries + 1

    def delay_before(self, attempt: int) -> float:
        """Return the pause in seconds before the given attempt number."""
        if attempt <= 1:
            return 0.0
        return min(self.delay * self.backoff ** (attempt - 2), self.max_delay)


@dataclass(frozen=True)
class Task:
    """One step of a workflow.

    Exactly one of ``shell`` and ``python`` is set. ``shell`` is either a
    command line (run through the platform shell) or an argv list (run
    directly). ``python`` is a ``module:callable`` reference.
    """

    id: str
    shell: str | tuple[str, ...] | None = None
    python: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    needs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    timeout: float | None = None
    when: str | None = None
    cwd: str | None = None
    description: str = ""

    @property
    def kind(self) -> str:
        """Return ``"python"`` or ``"shell"``."""
        return "python" if self.python is not None else "shell"


@dataclass(frozen=True)
class Workflow:
    """A validated workflow: a named DAG of tasks."""

    name: str
    tasks: dict[str, Task]
    env: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    max_parallel: int | None = None
    schedule: dict[str, Any] | None = None
    description: str = ""
    path: Path | None = None
    source_hash: str = ""

    @property
    def graph(self) -> dict[str, tuple[str, ...]]:
        """Return the dependency graph as ``task id -> ids it needs``."""
        return {task_id: task.needs for task_id, task in self.tasks.items()}

    @property
    def base_dir(self) -> Path:
        """Directory that relative paths and Python step imports resolve against."""
        return self.path.parent if self.path is not None else Path.cwd()
