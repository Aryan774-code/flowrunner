"""Parse and validate workflow definitions written in YAML.

Validation is strict on purpose: unknown keys are rejected so that a typo such
as ``need:`` or ``retrys:`` fails ``flowrunner validate`` instead of being
silently ignored at run time. All problems are reported in one pass.
"""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any

import yaml

from flowrunner.conditions import Condition
from flowrunner.dag import find_cycle, upstream_of
from flowrunner.errors import ConditionError, ScheduleError, WorkflowError
from flowrunner.models import RetryPolicy, Task, TriggerRule, Workflow, param_name_problems
from flowrunner.schedule import make_trigger

_TASK_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_PYTHON_TARGET = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*")

_WORKFLOW_KEYS = {"name", "description", "env", "params", "max_parallel", "schedule", "tasks"}
_TASK_KEYS = {
    "description",
    "shell",
    "python",
    "args",
    "needs",
    "env",
    "retries",
    "retry_delay",
    "retry_backoff",
    "retry_max_delay",
    "retry_jitter",
    "timeout",
    "grace_period",
    "when",
    "trigger",
    "cwd",
}


class _Loader(yaml.SafeLoader):
    """A ``SafeLoader`` that records duplicate keys.

    PyYAML silently keeps the last of two equal keys, which would drop a whole
    task without a word. The check runs while composing, before ``<<`` merges
    are expanded, so overriding a merged key stays legal.
    """

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.duplicates: list[str] = []

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        node = super().compose_mapping_node(anchor)
        seen: set[tuple[str, str]] = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode):
                continue
            if (key.tag, key.value) in seen:
                self.duplicates.append(f"duplicate key '{key.value}' on line {key.start_mark.line + 1}")
            seen.add((key.tag, key.value))
        return node


def load_workflow(path: str | Path) -> Workflow:
    """Read ``path``, validate it and return a :class:`Workflow`.

    Raises :class:`WorkflowError` when the file is missing, is not valid YAML,
    or describes an invalid workflow.
    """
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WorkflowError(f"cannot read workflow file: {exc.strerror or exc}", str(file_path)) from exc
    except UnicodeDecodeError as exc:
        raise WorkflowError(f"workflow file is not valid UTF-8: {exc}", str(file_path)) from exc
    try:
        loader = _Loader(text)
        try:
            data = loader.get_single_data()
        finally:
            loader.dispose()
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: e.g. the date 2026-13-45
        raise WorkflowError(f"invalid YAML: {exc}", str(file_path)) from exc
    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    resolved = file_path.resolve()
    try:
        workflow = parse_workflow(data, path=resolved, source_hash=source_hash)
    except WorkflowError as exc:
        if not loader.duplicates:
            raise
        raise WorkflowError([*loader.duplicates, *exc.problems], exc.source) from exc
    if loader.duplicates:
        raise WorkflowError(loader.duplicates, str(resolved))
    return workflow


def parse_workflow(data: Any, *, path: Path | None = None, source_hash: str = "") -> Workflow:
    """Validate already-parsed YAML data and build a :class:`Workflow`."""
    source = str(path) if path is not None else None
    if not isinstance(data, dict):
        raise WorkflowError("a workflow must be a YAML mapping with a 'tasks' key", source)

    problems: list[str] = []
    for key in sorted(set(map(str, data)) - _WORKFLOW_KEYS):
        problems.append(f"unknown top-level key '{key}'")

    name = data.get("name") or (path.stem if path is not None else "workflow")
    if not isinstance(name, str):
        problems.append("'name' must be a string")
        name = str(name)

    env = _string_mapping(data.get("env"), "env", problems)
    params = data.get("params") or {}
    if not isinstance(params, dict) or not all(isinstance(key, str) for key in params):
        problems.append("'params' must be a mapping with string keys")
        params = {}
    problems.extend(f"params: {problem}" for problem in param_name_problems(params))

    max_parallel = data.get("max_parallel")
    if max_parallel is not None and (
        isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or max_parallel < 1
    ):
        problems.append("'max_parallel' must be a positive integer")
        max_parallel = None

    schedule = data.get("schedule")
    if schedule is not None:
        schedule = _validate_schedule(schedule, problems)

    raw_tasks = data.get("tasks")
    tasks: dict[str, Task] = {}
    if not isinstance(raw_tasks, dict) or not raw_tasks:
        problems.append("'tasks' must be a non-empty mapping of task id -> definition")
    else:
        for task_id, spec in raw_tasks.items():
            task = _parse_task(task_id, spec, problems)
            if task is not None:
                tasks[task.id] = task
        _validate_graph(tasks, set(map(str, raw_tasks)), problems)

    if problems:
        raise WorkflowError(problems, source)
    return Workflow(
        name=name,
        tasks=tasks,
        env=env,
        params=dict(params),
        max_parallel=max_parallel,
        schedule=schedule,
        description=str(data.get("description") or ""),
        path=path,
        source_hash=source_hash,
    )


def _string_mapping(value: Any, label: str, problems: list[str]) -> dict[str, str]:
    """Validate an ``env`` style mapping and stringify its scalar values."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(f"{label} must be a mapping of NAME: value")
        return {}
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or isinstance(item, (dict, list)) or item is None:
            problems.append(f"{label}: entry {key!r} must map a string name to a scalar value")
            continue
        if not key or "=" in key or "\0" in key:
            problems.append(f"{label}: {key!r} is not a valid environment variable name")
            continue
        result[key] = str(item).lower() if isinstance(item, bool) else str(item)
    return result


def _number(spec: dict[str, Any], key: str, label: str, problems: list[str], *, minimum: float,
            maximum: float | None = None, exclusive: bool = False, integer: bool = False) -> Any:
    """Fetch an optional numeric option, recording a problem when it is invalid."""
    value = spec.get(key)
    if value is None:
        return None
    valid = not isinstance(value, bool) and isinstance(value, int if integer else (int, float))
    if valid:
        valid = (value > minimum if exclusive else value >= minimum) and (integer or _fits_float(value))
    if valid and maximum is not None:
        valid = value <= maximum
    if not valid:
        kind = "an integer" if integer else "a number"
        bound = f"> {minimum:g}" if exclusive else f">= {minimum:g}"
        if maximum is not None:
            bound += f" and <= {maximum:g}"
        problems.append(f"{label}: '{key}' must be {kind} {bound}")
        return None
    return value


def _fits_float(value: int | float) -> bool:
    """Return False for infinity, and for an integer literal that is too large for a float."""
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _parse_task(task_id: Any, spec: Any, problems: list[str]) -> Task | None:
    label = f"task '{task_id}'"
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        problems.append(f"{label}: id must start with a letter or '_' and contain only letters, digits, '_' and '-'")
        return None
    if not isinstance(spec, dict):
        problems.append(f"{label}: definition must be a mapping")
        return None

    before = len(problems)
    for key in sorted(set(map(str, spec)) - _TASK_KEYS):
        problems.append(f"{label}: unknown key '{key}'")

    shell = spec.get("shell")
    python = spec.get("python")
    if (shell is None) == (python is None):
        problems.append(f"{label}: exactly one of 'shell' and 'python' is required")
    if shell is not None:
        if isinstance(shell, list) and shell and all(isinstance(part, str) for part in shell):
            shell = tuple(shell)
        elif not (isinstance(shell, str) and shell.strip()):
            problems.append(f"{label}: 'shell' must be a command string or a non-empty list of strings")
    if python is not None and not (isinstance(python, str) and _PYTHON_TARGET.fullmatch(python)):
        problems.append(f"{label}: 'python' must look like 'package.module:callable'")

    args = spec.get("args") or {}
    if not isinstance(args, dict) or not all(isinstance(key, str) for key in args):
        problems.append(f"{label}: 'args' must be a mapping of keyword arguments")
        args = {}
    elif args and python is None:
        problems.append(f"{label}: 'args' is only valid for python steps")

    needs_raw = spec.get("needs") or []
    if isinstance(needs_raw, str):
        needs_raw = [needs_raw]
    if not isinstance(needs_raw, list) or not all(isinstance(need, str) for need in needs_raw):
        problems.append(f"{label}: 'needs' must be a task id or a list of task ids")
        needs_raw = []
    needs = tuple(dict.fromkeys(needs_raw))  # de-duplicate, keep order

    retries = _number(spec, "retries", label, problems, minimum=0, integer=True)
    delay = _number(spec, "retry_delay", label, problems, minimum=0)
    backoff = _number(spec, "retry_backoff", label, problems, minimum=1)
    max_delay = _number(spec, "retry_max_delay", label, problems, minimum=0)
    jitter = _number(spec, "retry_jitter", label, problems, minimum=0, maximum=1)
    timeout = _number(spec, "timeout", label, problems, minimum=0, exclusive=True)
    grace = _number(spec, "grace_period", label, problems, minimum=0)
    defaults = RetryPolicy()
    retry = RetryPolicy(
        retries=retries if retries is not None else defaults.retries,
        delay=float(delay) if delay is not None else defaults.delay,
        backoff=float(backoff) if backoff is not None else defaults.backoff,
        max_delay=float(max_delay) if max_delay is not None else defaults.max_delay,
        jitter=float(jitter) if jitter is not None else defaults.jitter,
    )

    when = spec.get("when")
    if isinstance(when, bool):  # YAML turns a bare `true` / `yes` into a boolean
        when = "true" if when else "false"
    if when is not None:
        if not isinstance(when, str):
            problems.append(f"{label}: 'when' must be an expression string")
            when = None
        else:
            try:
                Condition(when)
            except ConditionError as exc:
                problems.append(f"{label}: {exc}")

    trigger = spec.get("trigger")
    if trigger is None:
        trigger = TriggerRule.ALL_SUCCESS
    elif trigger not in TriggerRule.ALL:
        problems.append(f"{label}: 'trigger' must be one of {', '.join(TriggerRule.ALL)}")
    elif trigger != TriggerRule.ALL_SUCCESS and not needs_raw:
        problems.append(f"{label}: 'trigger: {trigger}' requires 'needs': it reacts to how those tasks end")

    cwd = spec.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        problems.append(f"{label}: 'cwd' must be a path string")
        cwd = None

    env = _string_mapping(spec.get("env"), f"{label}: env", problems)
    if len(problems) > before:
        return None
    return Task(
        id=task_id,
        shell=shell,
        python=python,
        args=dict(args),
        needs=needs,
        env=env,
        retry=retry,
        timeout=float(timeout) if timeout is not None else None,
        grace_period=float(grace) if grace is not None else None,
        when=when,
        cwd=cwd,
        description=str(spec.get("description") or ""),
        trigger=trigger,
    )


def _validate_graph(tasks: dict[str, Task], declared: set[str], problems: list[str]) -> None:
    """Check dependencies: unknown ids, self-references, cycles and ``when`` scope."""
    for task in tasks.values():
        for need in task.needs:
            if need == task.id:
                problems.append(f"task '{task.id}': a task cannot need itself")
            elif need not in declared:
                problems.append(f"task '{task.id}': needs unknown task '{need}'")

    graph = {task_id: [need for need in task.needs if need != task_id] for task_id, task in tasks.items()}
    cycle = find_cycle(graph)
    if cycle:
        problems.append(f"dependency cycle: {' -> '.join(cycle)}")
        return

    for task in tasks.values():
        if task.when is None:
            continue
        upstream = upstream_of(graph, task.id)
        for referenced in sorted(Condition(task.when).referenced_tasks() - upstream):
            reason = "is not defined" if referenced not in declared else f"is not upstream of '{task.id}' (add it to 'needs')"
            problems.append(f"task '{task.id}': 'when' refers to task '{referenced}', which {reason}")


def _validate_schedule(schedule: Any, problems: list[str]) -> dict[str, Any] | None:
    if not isinstance(schedule, dict) or set(schedule) - {"every", "cron"}:
        problems.append("'schedule' must be a mapping with either 'every' or 'cron'")
        return None
    try:
        make_trigger(every=schedule.get("every"), cron=schedule.get("cron"))
    except ScheduleError as exc:
        problems.append(f"schedule: {exc}")
        return None
    return {key: value for key, value in schedule.items() if value is not None}
