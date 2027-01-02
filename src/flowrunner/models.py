"""Immutable data model for workflows and tasks."""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

#: Prefix of the environment variables that carry run parameters.
PARAM_ENV_PREFIX = "FLOWRUNNER_PARAM_"
_PARAM_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def is_http_url(text: str) -> bool:
    """Return whether ``text`` is an address ``ready: {http: ...}`` can ask: http or https, with a host."""
    if any(character.isspace() or ord(character) < 32 for character in text):
        return False
    try:
        parts = urlsplit(text)
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def param_env_name(name: str) -> str:
    """Return the environment variable a parameter is exported as."""
    return PARAM_ENV_PREFIX + name.upper()


def param_name_problems(names: Iterable[str]) -> list[str]:
    """Explain what is wrong with a set of parameter names, if anything.

    Every parameter becomes a ``FLOWRUNNER_PARAM_<NAME>`` environment variable,
    so a name has to be usable there, and two names must not end up as the
    same variable (``Date`` and ``date``).
    """
    problems: list[str] = []
    exported: dict[str, str] = {}
    for name in names:
        if not isinstance(name, str) or not _PARAM_NAME.fullmatch(name):
            problems.append(
                f"parameter name {name!r} is not valid: use letters, digits and '_', not starting with a digit"
            )
            continue
        variable = param_env_name(name)
        other = exported.setdefault(variable, name)
        if other != name:
            problems.append(f"parameter names {other!r} and {name!r} collide: both are exported as {variable}")
    return problems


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
    #: States that do not change any more within one run or resume.
    FINISHED = SATISFIED | BLOCKING


class TriggerRule:
    """When a task runs, given how its dependencies ended.

    ``all_success``  every direct dependency succeeded or was skipped (default);
                     otherwise the task becomes ``upstream_failed``.
    ``always``       whatever the dependencies' outcome.
    ``on_failure``   at least one direct dependency is ``failed`` or
                     ``upstream_failed``; otherwise the task is ``skipped``.

    The last two wait until everything upstream, direct or transitive, has
    finished, so a clean-up step never overlaps with the work it cleans up.
    """

    ALL_SUCCESS = "all_success"
    ALWAYS = "always"
    ON_FAILURE = "on_failure"

    ALL = (ALL_SUCCESS, ALWAYS, ON_FAILURE)


@dataclass(frozen=True)
class RetryPolicy:
    """How often and how patiently a failing task is retried.

    ``retries`` is the number of *extra* attempts after the first one. The wait
    before attempt ``n`` (n >= 2) is ``delay * backoff ** (n - 2)``, capped at
    ``max_delay``.

    ``jitter`` (0 to 1) spreads that wait at random by up to the given share in
    either direction, so that many tasks failing together do not all retry at
    the same moment. The result never exceeds ``max_delay``.
    """

    retries: int = 0
    delay: float = 1.0
    backoff: float = 2.0
    max_delay: float = 60.0
    jitter: float = 0.0

    @property
    def max_attempts(self) -> int:
        """Total number of attempts including the first."""
        return self.retries + 1

    def delay_before(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """Return the pause in seconds before the given attempt number.

        ``rng`` returns a number in ``[0, 1)``; it is only used with ``jitter``.
        """
        if attempt <= 1:
            return 0.0
        if self.delay == 0:
            return 0.0
        try:
            delay = self.delay * self.backoff ** (attempt - 2)
        except OverflowError:  # too large for a float, so certainly above the cap
            return self.max_delay
        delay = min(delay, self.max_delay)
        if self.jitter:
            delay *= 1.0 + self.jitter * (2.0 * rng() - 1.0)
        return max(0.0, min(delay, self.max_delay))


class Capture:
    """What becomes of a shell step's standard output (``capture``)."""

    JSON = "json"
    TEXT = "text"

    ALL = (JSON, TEXT)


@dataclass(frozen=True)
class Ready:
    """How to tell that a helper process (``background: true``) can be used.

    At most one of ``port``, ``file``, ``log`` and ``http`` is set; with none
    of them the helper counts as ready once it has started and is still there
    a moment later. ``port`` may still hold a ``${{ ... }}`` placeholder as text.
    """

    port: int | str | None = None
    host: str = "127.0.0.1"
    file: str | None = None
    log: str | None = None
    timeout: float = 30.0
    http: str | None = None

    def describe(self) -> str:
        """Say what is being waited for, for error messages."""
        if self.port is not None:
            return f"port {self.port} on {self.host}"
        if self.file is not None:
            return f"file {self.file}"
        if self.log is not None:
            return f"output matching {self.log!r}"
        if self.http is not None:
            return f"GET {self.http} to answer with a 2xx status"
        return "the process to start"


@dataclass(frozen=True)
class Task:
    """One step of a workflow.

    Exactly one of ``shell`` and ``python`` is set. ``shell`` is either a
    command line (run through the platform shell) or an argv list (run
    directly). ``python`` is a ``module:callable`` reference.

    ``capture`` turns the standard output of a shell step into the task's
    output. ``produces`` lists files the step has to leave behind.
    ``ok_exit_codes`` are the exit codes of a shell step that count as success.
    ``background`` makes the step a helper process that stays until the tasks
    that need it have ended (see :class:`Ready`).
    """

    id: str
    shell: str | tuple[str, ...] | None = None
    python: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    needs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    timeout: float | None = None
    grace_period: float | None = None
    when: str | None = None
    cwd: str | None = None
    description: str = ""
    trigger: str = TriggerRule.ALL_SUCCESS
    capture: str | None = None
    produces: tuple[str, ...] = ()
    background: bool = False
    ready: Ready | None = None
    ok_exit_codes: tuple[int, ...] = (0,)
    #: Set when the values are filled in: the items of a ``shell`` list that had a placeholder, as written.
    filled_in: dict[int, str] = field(default_factory=dict)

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
