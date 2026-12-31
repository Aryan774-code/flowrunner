"""flowrunner: a lightweight YAML workflow automation engine.

The public API is intentionally small:

* :func:`flowrunner.loader.load_workflow` parses and validates a workflow file.
* :class:`flowrunner.engine.Engine` runs or resumes a workflow.
* :class:`flowrunner.store.Store` persists run state in SQLite.
* :func:`flowrunner.api.run_workflow`, :func:`flowrunner.api.resume_run` and
  :func:`flowrunner.api.get_run` do the above in one call and return the run
  report that ``--json`` prints.

The names below are imported lazily (PEP 562). Every Python step starts a
child interpreter that imports this package, and it should not pay for loading
the YAML parser and the scheduler just to call one function.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

#: The one place the version is written; packaging reads it from here.
__version__ = "0.4.2"

_EXPORTS = {
    "Engine": "flowrunner.engine",
    "RunSummary": "flowrunner.engine",
    "FlowrunnerError": "flowrunner.errors",
    "WorkflowError": "flowrunner.errors",
    "load_workflow": "flowrunner.loader",
    "parse_workflow": "flowrunner.loader",
    "Status": "flowrunner.models",
    "Task": "flowrunner.models",
    "Workflow": "flowrunner.models",
    "Store": "flowrunner.store",
    "get_run": "flowrunner.api",
    "resume_run": "flowrunner.api",
    "run_workflow": "flowrunner.api",
}

__all__ = [
    "Engine",
    "FlowrunnerError",
    "RunSummary",
    "Status",
    "Store",
    "Task",
    "Workflow",
    "WorkflowError",
    "__version__",
    "get_run",
    "load_workflow",
    "parse_workflow",
    "resume_run",
    "run_workflow",
]

if TYPE_CHECKING:  # pragma: no cover - for type checkers and IDEs only
    from flowrunner.api import get_run, resume_run, run_workflow
    from flowrunner.engine import Engine, RunSummary
    from flowrunner.errors import FlowrunnerError, WorkflowError
    from flowrunner.loader import load_workflow, parse_workflow
    from flowrunner.models import Status, Task, Workflow
    from flowrunner.store import Store


def __getattr__(name: str) -> Any:
    """Resolve the public names on first access."""
    if name in _EXPORTS:
        value = getattr(importlib.import_module(_EXPORTS[name]), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
