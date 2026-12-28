"""The scheduler: turns a workflow into running processes.

The engine keeps one loop on the calling thread. On every pass it

1. applies the trigger rule of every task whose dependencies have ended, which
   marks some as ``upstream_failed`` or ``skipped``,
2. evaluates ``when`` for the tasks that may run and either skips them or hands
   them to a thread pool,
3. waits for the first running task to finish and records its outcome.

Independent tasks therefore run in parallel (bounded by ``max_parallel``),
and a failure only stops the branch that depends on it; unrelated branches
keep going so that a later ``resume`` has as little left to do as possible.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from flowrunner.conditions import Condition
from flowrunner.dag import topological_order, upstream_of
from flowrunner.errors import ConditionError, FlowrunnerError
from flowrunner.executor import AttemptResult, run_attempt
from flowrunner.loader import load_workflow
from flowrunner.locks import RunLock
from flowrunner.logs import EventLog, task_log_path
from flowrunner.models import Status, Task, TriggerRule, Workflow, param_env_name, param_name_problems
from flowrunner.store import Store, utc_now

DEFAULT_MAX_PARALLEL = 4


@dataclass(frozen=True)
class RunSummary:
    """What happened in one ``run`` or ``resume`` invocation."""

    run_id: str
    workflow: str
    status: str
    tasks: dict[str, str]
    duration: float

    @property
    def ok(self) -> bool:
        """True when every task succeeded or was skipped."""
        return self.status == Status.SUCCESS

    @property
    def counts(self) -> dict[str, int]:
        """Number of tasks per final status."""
        return dict(Counter(self.tasks.values()))


def new_run_id(now: datetime | None = None) -> str:
    """Return a sortable, collision-resistant run id such as ``20260101-120000-a1b2c3``."""
    moment = now or datetime.now(timezone.utc)
    return f"{moment:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def _param_env(params: dict[str, Any]) -> dict[str, str]:
    """Expose run parameters to steps as ``FLOWRUNNER_PARAM_<NAME>`` variables."""
    return {param_env_name(key): _param_text(value) for key, value in params.items()}


def _param_text(value: Any) -> str:
    """Render a parameter for the environment: strings as they are, the rest as JSON.

    So ``true``, ``5``, ``null`` and ``["a", "b"]`` read the same in a shell
    step as in the workflow file, and a list can be parsed again.
    """
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _check_param_names(params: dict[str, Any]) -> None:
    """Refuse parameters that cannot be exported, e.g. ``--param Date=`` next to ``date``."""
    problems = param_name_problems(params)
    if problems:
        raise FlowrunnerError("; ".join(problems))


def _plain_params(params: dict[str, Any]) -> dict[str, Any]:
    """Convert parameters to plain JSON data.

    They are stored as JSON, so without this a YAML date would be a ``date`` in
    the first run and a string after a resume, and ``when`` could flip.
    """
    try:
        plain: dict[str, Any] = json.loads(json.dumps(params, default=str))
    except (TypeError, ValueError, RecursionError) as exc:
        raise FlowrunnerError(f"run parameters cannot be stored as JSON: {exc}") from exc
    return plain


class Engine:
    """Runs and resumes workflows, persisting every state change to a :class:`Store`."""

    def __init__(
        self,
        store: Store,
        state_dir: str | Path,
        *,
        console: TextIO | None = None,
        max_parallel: int | None = None,
    ) -> None:
        if max_parallel is not None and max_parallel < 1:
            raise FlowrunnerError("max_parallel must be at least 1")
        self.store = store
        # Absolute, because tasks run with the workflow's directory as their cwd.
        self.state_dir = Path(state_dir).resolve()
        self.console = console
        self.max_parallel = max_parallel

    # -- public API --------------------------------------------------------

    def run(self, workflow: Workflow, params: dict[str, Any] | None = None) -> RunSummary:
        """Start a new run of ``workflow`` and block until it finishes."""
        merged = _plain_params({**workflow.params, **(params or {})})
        _check_param_names(merged)
        run_id = new_run_id()
        with self._lock(run_id):
            self.store.create_run(run_id, workflow, merged)
            return self._execute(workflow, run_id, merged)

    def resume(
        self,
        run_id: str,
        *,
        params: dict[str, Any] | None = None,
        workflow: Workflow | None = None,
    ) -> RunSummary:
        """Continue a failed or interrupted run.

        Tasks that already succeeded are not run again; their stored outputs
        remain available to downstream steps. The workflow file is re-read, so
        a fix made to it (or to a step) since the failure takes effect.

        Raises :class:`RunLockedError` when the run is still being executed.
        """
        with self._lock(self.store.get_run(run_id).id) as lock:
            return self._resume_locked(lock.run_id, params, workflow)

    def _lock(self, run_id: str) -> RunLock:
        """Return the lock that must be held while a run is executed."""
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        return RunLock(run_dir / "run.lock", run_id)

    def _run_dir(self, run_id: str) -> Path:
        return self.state_dir / "runs" / run_id

    def _resume_locked(self, run_id: str, params: dict[str, Any] | None, workflow: Workflow | None) -> RunSummary:
        # Read under the lock: the previous holder may just have finished the run.
        record = self.store.get_run(run_id)
        if record.status == Status.SUCCESS:
            raise FlowrunnerError(f"run {record.id} already succeeded; nothing to resume")
        if workflow is None:
            if not record.workflow_path:
                raise FlowrunnerError(f"run {record.id} has no workflow file recorded; pass the workflow explicitly")
            workflow = load_workflow(record.workflow_path)
        changed = bool(record.workflow_hash) and record.workflow_hash != workflow.source_hash
        merged = _plain_params({**workflow.params, **record.params, **(params or {})})
        _check_param_names(merged)
        # A task below a skipped one may have succeeded. If the skipped task
        # runs this time, that result is stale (see `_revived`).
        revivable = {
            task.task_id
            for task in self.store.get_tasks(record.id)
            if task.status == Status.SKIPPED and task.task_id in workflow.tasks
        }
        reset = self.store.prepare_resume(record.id, workflow)
        self.store.update_run(record.id, params=merged)
        return self._execute(workflow, record.id, merged, resume=record.resumes + 1, reset=reset,
                             workflow_changed=changed, revivable=revivable)

    # -- scheduling loop ---------------------------------------------------

    def _execute(
        self,
        workflow: Workflow,
        run_id: str,
        params: dict[str, Any],
        *,
        resume: int = 0,
        reset: list[str] | None = None,
        workflow_changed: bool = False,
        revivable: set[str] | None = None,
    ) -> RunSummary:
        run_dir = self._run_dir(run_id)
        revivable = set(revivable or ())
        records = {record.task_id: record for record in self.store.get_tasks(run_id)}
        status = {task_id: records[task_id].status for task_id in workflow.tasks}
        attempts = {task_id: records[task_id].attempts for task_id in workflow.tasks}
        outputs = {task_id: records[task_id].output for task_id in workflow.tasks}
        order = topological_order(workflow.graph)
        upstream = {task_id: upstream_of(workflow.graph, task_id) for task_id in order}
        workers = self.max_parallel or workflow.max_parallel or DEFAULT_MAX_PARALLEL
        cancel = threading.Event()
        started = time.monotonic()
        interrupted = False

        with EventLog(run_dir / "events.jsonl", run_id, self.console) as log:
            self.store.update_run(run_id, status=Status.RUNNING, started_at=utc_now())
            if resume:
                kept = len(workflow.tasks) - len(reset or [])
                log.emit(
                    "run_resumed",
                    f"resuming {workflow.name} ({run_id}): {kept} task(s) kept, {len(reset or [])} to run",
                    workflow=workflow.name,
                    rerun=reset or [],
                )
                if workflow_changed:
                    log.emit("workflow_changed", "workflow file changed since the run was created", level="warning")
            else:
                log.emit(
                    "run_started",
                    f"started {workflow.name} ({run_id}): {len(workflow.tasks)} task(s), max_parallel={workers}",
                    workflow=workflow.name,
                    params=params,
                    max_parallel=workers,
                )

            futures: dict[Future[AttemptResult], str] = {}
            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="flowrunner")
            try:
                while True:
                    self._schedule(workflow, run_id, params, order, upstream, status, attempts, outputs, futures, pool,
                                   log, cancel, run_dir, resume, revivable)
                    if not futures:
                        break
                    # A timed wait keeps Ctrl+C responsive on Windows, where an untimed
                    # wait on a lock cannot be interrupted.
                    done, _ = wait(futures, timeout=0.2, return_when=FIRST_COMPLETED)
                    for future in done:
                        task_id = futures.pop(future)
                        self._record(run_id, task_id, future.result(), status, outputs, log)
            except KeyboardInterrupt:
                interrupted = True
                # Withdraw tasks still queued for a worker first: they stay pending.
                running = {future: task_id for future, task_id in futures.items() if not future.cancel()}
                cancel.set()
                log.emit("run_interrupted", "interrupted, stopping running tasks", level="warning")
                for future, task_id in running.items():
                    self._record(run_id, task_id, future.result(), status, outputs, log)
            except BaseException:  # e.g. the database is gone: do not leave tasks running unattended
                for future in futures:
                    future.cancel()
                cancel.set()
                raise
            finally:
                pool.shutdown(wait=True)

            finished_ok = all(state in Status.SATISFIED for state in status.values())
            final = Status.SUCCESS if finished_ok and not interrupted else Status.FAILED
            duration = time.monotonic() - started
            self.store.update_run(run_id, status=final, finished_at=utc_now())
            counts = Counter(status.values())
            breakdown = ", ".join(f"{count} {state}" for state, count in sorted(counts.items()))
            log.emit(
                "run_finished",
                f"finished: {final} ({breakdown}) in {duration:.2f}s",
                level="info" if final == Status.SUCCESS else "error",
                status=final,
                counts=dict(counts),
                duration=round(duration, 3),
            )

        summary = RunSummary(run_id=run_id, workflow=workflow.name, status=final, tasks=dict(status), duration=duration)
        if interrupted:
            raise KeyboardInterrupt
        return summary

    def _schedule(
        self,
        workflow: Workflow,
        run_id: str,
        params: dict[str, Any],
        order: list[str],
        upstream: dict[str, set[str]],
        status: dict[str, str],
        attempts: dict[str, int],
        outputs: dict[str, Any],
        futures: dict[Future[AttemptResult], str],
        pool: ThreadPoolExecutor,
        log: EventLog,
        cancel: threading.Event,
        run_dir: Path,
        resume: int,
        revivable: set[str],
    ) -> None:
        """Resolve every task that can be decided now; submit the runnable ones.

        ``revivable`` holds the tasks that were skipped before this resume and
        have not been decided again yet. Everything below them waits.
        """
        submitted = set(futures.values())
        progressed = True
        while progressed:
            progressed = False
            for task_id in order:
                if status[task_id] != Status.PENDING or task_id in submitted:
                    continue
                task = workflow.tasks[task_id]
                if revivable and not revivable.isdisjoint(upstream[task_id]):
                    continue  # a kept result above this task may still be withdrawn
                failed = [need for need in task.needs if status[need] in Status.BLOCKING]
                if failed and task.trigger == TriggerRule.ALL_SUCCESS:
                    self._revived(run_id, task_id, order, upstream, status, attempts, outputs, log, revivable)
                    status[task_id] = Status.UPSTREAM_FAILED
                    self.store.update_task(
                        run_id, task_id, status=Status.UPSTREAM_FAILED, error=f"upstream failed: {', '.join(failed)}"
                    )
                    log.emit("task_upstream_failed", f"not run: upstream failed ({', '.join(failed)})",
                             task=task_id, level="warning")
                    progressed = True
                    continue
                # Clean-up style tasks wait for everything upstream. Their direct
                # dependencies can be blocked while a sibling branch is still busy.
                awaited = task.needs if task.trigger == TriggerRule.ALL_SUCCESS else upstream[task_id]
                if not all(status[other] in Status.FINISHED for other in awaited):
                    continue
                if task.trigger == TriggerRule.ON_FAILURE and not failed:
                    revivable.discard(task_id)  # skipped again: what follows it is still valid
                    self._skip(run_id, task_id, "no dependency failed (trigger: on_failure)", status, log,
                               trigger=task.trigger)
                    progressed = True
                    continue

                env = self._task_env(workflow, task, run_id, params)
                if task.when is not None:
                    namespace = {
                        "params": params,
                        "env": env,
                        "tasks": {
                            other: {"status": status[other], "output": outputs.get(other), "attempts": attempts[other]}
                            # `tasks[params.x]` is not checked by the loader. Like `outputs`
                            # below, it must not expose a state that depends on timing.
                            for other in workflow.tasks
                            if other in upstream[task_id]
                        },
                    }
                    try:
                        should_run = Condition(task.when).evaluate(namespace)
                    except ConditionError as exc:
                        self._revived(run_id, task_id, order, upstream, status, attempts, outputs, log, revivable)
                        status[task_id] = Status.FAILED
                        self.store.update_task(run_id, task_id, status=Status.FAILED, error=str(exc),
                                               finished_at=utc_now())
                        log.emit("task_failed", str(exc), task=task_id, level="error")
                        progressed = True
                        continue
                    if not should_run:
                        revivable.discard(task_id)
                        self._skip(run_id, task_id, f"condition is false ({task.when})", status, log, when=task.when)
                        progressed = True
                        continue

                self._revived(run_id, task_id, order, upstream, status, attempts, outputs, log, revivable)
                context = {
                    "run_id": run_id,
                    "workflow": workflow.name,
                    "task": task_id,
                    "params": params,
                    # Only upstream outputs: what a step sees must not depend on timing.
                    "outputs": {
                        other: outputs[other]
                        for other in workflow.tasks
                        if other in upstream[task_id] and status[other] == Status.SUCCESS
                    },
                    # Lets a notification step say what went wrong.
                    "statuses": {other: status[other] for other in workflow.tasks if other in upstream[task_id]},
                    "workflow_dir": str(workflow.base_dir),
                    "state_dir": str(self.state_dir),
                }
                future = pool.submit(self._run_task, workflow, task, run_id, env, context, attempts, log, cancel, run_dir,
                                     resume)
                futures[future] = task_id
                submitted.add(task_id)

    def _revived(
        self,
        run_id: str,
        task_id: str,
        order: list[str],
        upstream: dict[str, set[str]],
        status: dict[str, str],
        attempts: dict[str, int],
        outputs: dict[str, Any],
        log: EventLog,
        revivable: set[str],
    ) -> None:
        """Withdraw the kept results below a task that was skipped and is not skipped now.

        Those tasks ran as if ``task_id`` did not exist. Now it runs (or fails),
        so they have to follow it again. None of them can be running: the
        scheduler holds back everything below an undecided revivable task.
        """
        if task_id not in revivable:
            return
        revivable.discard(task_id)
        stale = [other for other in order if task_id in upstream[other] and status[other] == Status.SUCCESS]
        for other in stale:
            status[other] = Status.PENDING
            attempts[other] = 0
            outputs[other] = None
            self.store.update_task(run_id, other, status=Status.PENDING, attempts=0, exit_code=None, error=None,
                                   output=None, started_at=None, finished_at=None, duration=None)
        if stale:
            log.emit("tasks_reset", f"was skipped before and is not now; running again: {', '.join(stale)}",
                     task=task_id, rerun=stale)

    def _skip(self, run_id: str, task_id: str, reason: str, status: dict[str, str], log: EventLog,
              **fields: Any) -> None:
        """Mark a task as skipped."""
        status[task_id] = Status.SKIPPED
        self.store.update_task(run_id, task_id, status=Status.SKIPPED, finished_at=utc_now())
        log.emit("task_skipped", f"skipped: {reason}", task=task_id, **fields)

    def _record(
        self,
        run_id: str,
        task_id: str,
        result: AttemptResult,
        status: dict[str, str],
        outputs: dict[str, Any],
        log: EventLog,
    ) -> None:
        """Persist the final outcome of a task."""
        status[task_id] = Status.SUCCESS if result.ok else Status.FAILED
        outputs[task_id] = result.output if result.ok else None
        self.store.update_task(
            run_id,
            task_id,
            status=status[task_id],
            exit_code=result.exit_code,
            error=result.error,
            output=outputs[task_id],
            finished_at=utc_now(),
            duration=round(result.duration, 3),
        )
        if result.ok:
            log.emit("task_succeeded", f"success in {result.duration:.2f}s", task=task_id,
                     duration=round(result.duration, 3))
        else:
            log.emit("task_failed", f"failed: {result.error}", task=task_id, level="error",
                     error=result.error, exit_code=result.exit_code, duration=round(result.duration, 3))

    # -- worker side -------------------------------------------------------

    def _task_env(self, workflow: Workflow, task: Task, run_id: str, params: dict[str, Any]) -> dict[str, str]:
        """Build the environment for a task: process env < workflow env < task env."""
        env = dict(os.environ)
        env.update(workflow.env)
        env.update(task.env)
        env.update(_param_env(params))
        env["FLOWRUNNER_RUN_ID"] = run_id
        env["FLOWRUNNER_WORKFLOW"] = workflow.name
        env["FLOWRUNNER_TASK"] = task.id
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _run_task(
        self,
        workflow: Workflow,
        task: Task,
        run_id: str,
        env: dict[str, str],
        context: dict[str, Any],
        attempts: dict[str, int],
        log: EventLog,
        cancel: threading.Event,
        run_dir: Path,
        resume: int,
    ) -> AttemptResult:
        """Run a task with its retry policy. Executes on a worker thread."""
        started = time.monotonic()
        cwd = workflow.base_dir / task.cwd if task.cwd else workflow.base_dir
        policy = task.retry
        result = AttemptResult(ok=False, error="not started")
        try:
            for attempt in range(1, policy.max_attempts + 1):
                if cancel.is_set():
                    result = AttemptResult(ok=False, error="cancelled", cancelled=True)
                    break
                attempts[task.id] = attempt
                fields: dict[str, Any] = {"status": Status.RUNNING, "attempts": attempt}
                if attempt == 1:
                    fields["started_at"] = utc_now()
                self.store.update_task(run_id, task.id, **fields)
                log.emit("task_started", f"started (attempt {attempt}/{policy.max_attempts})", task=task.id,
                         attempt=attempt, max_attempts=policy.max_attempts, kind=task.kind)
                result = run_attempt(
                    task,
                    env={**env, "FLOWRUNNER_ATTEMPT": str(attempt)},
                    cwd=cwd,
                    log_path=task_log_path(run_dir, task.id),
                    work_dir=run_dir,
                    attempt=attempt,
                    context={**context, "attempt": attempt},
                    sys_path=[str(workflow.base_dir)],
                    cancel=cancel,
                    resume=resume,
                )
                if result.ok or result.cancelled or attempt == policy.max_attempts:
                    break
                delay = policy.delay_before(attempt + 1)
                log.emit("task_retry", f"attempt {attempt} failed ({result.error}); retrying in {delay:g}s",
                         task=task.id, level="warning", attempt=attempt, error=result.error, delay=delay)
                if cancel.wait(min(delay, threading.TIMEOUT_MAX)):
                    result.cancelled = True
                    result.error = "cancelled"
                    break
        except Exception as exc:  # never let a worker crash take the scheduler down
            result = AttemptResult(ok=False, error=f"internal error: {type(exc).__name__}: {exc}")
        result.duration = time.monotonic() - started
        return result
