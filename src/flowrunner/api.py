"""A small entry point for programs that would rather import than run a command.

::

    from flowrunner import run_workflow

    report = run_workflow("pipeline.yml", {"rows": 200}, state_dir=".flowrunner")
    if report["status"] != "success":
        ...

Every function returns the *run report*: the dictionary that
``flowrunner run --json`` and ``flowrunner status RUN_ID --json`` print. Its
shape is written down in ``docs/integration.md``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TextIO

from flowrunner.engine import Engine
from flowrunner.errors import FlowrunnerError
from flowrunner.loader import load_workflow
from flowrunner.locks import is_locked
from flowrunner.models import Status, Workflow
from flowrunner.store import RunRecord, Store

#: Version of the JSON shapes described in docs/integration.md.
SCHEMA_VERSION = 1

#: Shown for a run the database calls running while nobody executes it.
INTERRUPTED = "interrupted"

DEFAULT_STATE_DIR = ".flowrunner"


def is_interrupted(state_dir: Path, run: RunRecord) -> bool:
    """Tell whether a run that looks unfinished has lost its runner.

    A runner that is killed outright cannot record that. The run lock goes
    away with the process, though, so "unfinished and not locked" means that
    nobody is working on the run any more.
    """
    if run.status not in (Status.RUNNING, Status.PENDING):
        return False
    return not is_locked(state_dir / "runs" / run.id / "run.lock")


def run_report(store: Store, run: RunRecord, state_dir: str | Path) -> dict[str, Any]:
    """Return the run report of ``run``: the run and its tasks as plain JSON data."""
    interrupted = is_interrupted(Path(state_dir), run)
    return {
        "schema_version": SCHEMA_VERSION,
        "id": run.id,
        "workflow": run.workflow_name,
        "workflow_path": run.workflow_path,
        "status": INTERRUPTED if interrupted else run.status,
        "params": run.params,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "resumes": run.resumes,
        "tasks": [
            {
                "id": task.task_id,
                "status": INTERRUPTED if interrupted and task.status == Status.RUNNING else task.status,
                "attempts": task.attempts,
                "exit_code": task.exit_code,
                "duration": task.duration,
                "error": task.error,
                "output": task.output,
            }
            for task in store.get_tasks(run.id)
        ],
    }


def _store_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "flowrunner.db"


def _existing_store(state_dir: str | Path) -> Store:
    """Open the state database without creating one where there is none."""
    path = _store_path(state_dir)
    if not path.exists():
        raise FlowrunnerError(f"no run state found in {state_dir}")
    return Store(path)


def run_workflow(
    workflow: str | Path | Workflow,
    params: dict[str, Any] | None = None,
    *,
    state_dir: str | Path = DEFAULT_STATE_DIR,
    max_parallel: int | None = None,
    console: TextIO | None = None,
) -> dict[str, Any]:
    """Run a workflow once, wait for it and return its run report.

    ``workflow`` is the path of a workflow file or a loaded
    :class:`~flowrunner.models.Workflow`. ``console`` receives one line per
    event (for example ``sys.stderr``); nothing is printed without it. A run
    that fails is not an exception: look at ``report["status"]``. Raises
    :class:`~flowrunner.errors.WorkflowError` for an invalid file and
    ``KeyboardInterrupt`` when the run is interrupted.
    """
    loaded = workflow if isinstance(workflow, Workflow) else load_workflow(workflow)
    with Store(_store_path(state_dir)) as store:
        summary = Engine(store, state_dir, console=console, max_parallel=max_parallel).run(loaded, params)
        return run_report(store, store.get_run(summary.run_id), state_dir)


def resume_run(
    run_id: str,
    params: dict[str, Any] | None = None,
    *,
    state_dir: str | Path = DEFAULT_STATE_DIR,
    max_parallel: int | None = None,
    console: TextIO | None = None,
) -> dict[str, Any]:
    """Continue a failed or interrupted run and return its run report.

    Raises :class:`~flowrunner.errors.RunNotFoundError` for an unknown id and
    :class:`~flowrunner.errors.FlowrunnerError` for a run that already succeeded.
    """
    with _existing_store(state_dir) as store:
        summary = Engine(store, state_dir, console=console, max_parallel=max_parallel).resume(run_id, params=params)
        return run_report(store, store.get_run(summary.run_id), state_dir)


def get_run(run_id: str, *, state_dir: str | Path = DEFAULT_STATE_DIR) -> dict[str, Any]:
    """Return the run report of a stored run (``run_id`` may be a unique prefix)."""
    with _existing_store(state_dir) as store:
        return run_report(store, store.get_run(run_id), state_dir)
