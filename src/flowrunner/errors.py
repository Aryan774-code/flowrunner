"""Exception types raised by flowrunner."""

from __future__ import annotations

from collections.abc import Sequence


class FlowrunnerError(Exception):
    """Base class for every error flowrunner raises on purpose."""


class WorkflowError(FlowrunnerError):
    """A workflow definition is invalid.

    All problems found in one validation pass are collected so the user can
    fix them together instead of one per invocation.
    """

    def __init__(self, problems: Sequence[str] | str, source: str | None = None) -> None:
        self.problems: list[str] = [problems] if isinstance(problems, str) else list(problems)
        self.source = source
        prefix = f"{source}: " if source else ""
        if len(self.problems) == 1:
            message = f"{prefix}{self.problems[0]}"
        else:
            listing = "\n".join(f"  - {problem}" for problem in self.problems)
            message = f"{prefix}{len(self.problems)} problems found\n{listing}"
        super().__init__(message)


class ConditionError(FlowrunnerError):
    """A ``when`` expression is malformed or could not be evaluated."""


class ScheduleError(FlowrunnerError):
    """An interval or cron expression is invalid."""


class RunNotFoundError(FlowrunnerError):
    """No stored run matches the requested run id."""


class RunLockedError(FlowrunnerError):
    """Another process is executing the run right now."""
