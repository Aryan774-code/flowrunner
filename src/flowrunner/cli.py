"""Command-line interface: ``flowrunner validate | run | status | resume | schedule``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from flowrunner import __version__
from flowrunner.dag import execution_levels
from flowrunner.engine import DEFAULT_MAX_PARALLEL, Engine, RunSummary
from flowrunner.errors import FlowrunnerError
from flowrunner.loader import load_workflow
from flowrunner.models import Status
from flowrunner.schedule import Scheduler, make_trigger
from flowrunner.store import RunRecord, Store

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130


def _state_dir(args: argparse.Namespace) -> Path:
    """Resolve the state directory: ``--state-dir`` > ``$FLOWRUNNER_HOME`` > ``./.flowrunner``."""
    return Path(args.state_dir or os.environ.get("FLOWRUNNER_HOME") or ".flowrunner")


def _open_store(args: argparse.Namespace) -> Store:
    return Store(_state_dir(args) / "flowrunner.db")


def parse_params(pairs: Sequence[str] | None) -> dict[str, Any]:
    """Turn ``KEY=VALUE`` strings into a dict.

    Values are decoded as JSON when possible (``5`` -> int, ``true`` -> bool,
    ``[1,2]`` -> list) and kept as plain strings otherwise.
    """
    params: dict[str, Any] = {}
    for pair in pairs or ():
        key, separator, raw = pair.partition("=")
        if not separator or not key:
            raise FlowrunnerError(f"invalid --param {pair!r}: expected KEY=VALUE")
        try:
            params[key] = json.loads(raw)
        except ValueError:
            params[key] = raw
    return params


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Render a plain left-aligned text table."""
    widths = [max(len(str(cell)) for cell in column) for column in zip(headers, *rows)]
    lines = ["  ".join(str(cell).ljust(width) for cell, width in zip(row, widths)).rstrip() for row in (headers, *rows)]
    return "\n".join(lines)


def _short_time(value: str | None) -> str:
    """Format a stored ISO timestamp as ``YYYY-MM-DD HH:MM:SS`` (UTC)."""
    if not value:
        return "-"
    return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")


def _print_summary(summary: RunSummary) -> None:
    counts = summary.counts
    parts = ", ".join(f"{counts[state]} {state}" for state in sorted(counts))
    print(f"Run {summary.run_id}: {summary.status} ({parts}) in {summary.duration:.2f}s")
    if not summary.ok:
        print(f"Inspect with: flowrunner status {summary.run_id}")
        print(f"Resume with:  flowrunner resume {summary.run_id}")


# -- commands ---------------------------------------------------------------


def cmd_validate(args: argparse.Namespace) -> int:
    """Validate a workflow file and print its execution plan."""
    workflow = load_workflow(args.workflow)
    levels = execution_levels(workflow.graph)
    parallel = workflow.max_parallel or DEFAULT_MAX_PARALLEL
    print(f"OK: {workflow.name} ({args.workflow})")
    print(f"  {len(workflow.tasks)} task(s) in {len(levels)} level(s), max_parallel={parallel}")
    for index, level in enumerate(levels, start=1):
        print(f"  level {index}: {', '.join(level)}")
    if workflow.schedule:
        key, value = next(iter(workflow.schedule.items()))
        print(f"  schedule: {key} {value}")
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    """Run a workflow once."""
    workflow = load_workflow(args.workflow)
    params = parse_params(args.param)
    with _open_store(args) as store:
        engine = Engine(store, _state_dir(args), console=None if args.quiet else sys.stdout,
                        max_parallel=args.max_parallel)
        summary = engine.run(workflow, params)
    _print_summary(summary)
    return EXIT_OK if summary.ok else EXIT_RUN_FAILED


def cmd_resume(args: argparse.Namespace) -> int:
    """Resume a failed or interrupted run."""
    params = parse_params(args.param)
    with _open_store(args) as store:
        engine = Engine(store, _state_dir(args), console=None if args.quiet else sys.stdout,
                        max_parallel=args.max_parallel)
        summary = engine.resume(args.run_id, params=params)
    _print_summary(summary)
    return EXIT_OK if summary.ok else EXIT_RUN_FAILED


def _run_as_dict(store: Store, run: RunRecord) -> dict[str, Any]:
    tasks = store.get_tasks(run.id)
    return {
        "id": run.id,
        "workflow": run.workflow_name,
        "workflow_path": run.workflow_path,
        "status": run.status,
        "params": run.params,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "resumes": run.resumes,
        "tasks": [
            {
                "id": task.task_id,
                "status": task.status,
                "attempts": task.attempts,
                "exit_code": task.exit_code,
                "duration": task.duration,
                "error": task.error,
                "output": task.output,
            }
            for task in tasks
        ],
    }


def cmd_status(args: argparse.Namespace) -> int:
    """List recent runs, or show the tasks of one run."""
    state_dir = _state_dir(args)
    if not (state_dir / "flowrunner.db").exists():
        if args.run_id:
            raise FlowrunnerError(f"no run state found in {state_dir}")
        print(json.dumps([]) if args.json else f"No runs recorded in {state_dir}.")
        return EXIT_OK

    with _open_store(args) as store:
        if args.run_id:
            run = store.get_run(args.run_id)
            detail = _run_as_dict(store, run)
            if args.json:
                print(json.dumps(detail, indent=2))
                return EXIT_OK
            print(f"Run {run.id}  workflow={run.workflow_name}  status={run.status}  resumes={run.resumes}")
            print(f"  created {_short_time(run.created_at)} UTC, finished {_short_time(run.finished_at)} UTC")
            if run.params:
                print(f"  params: {json.dumps(run.params)}")
            print(f"  logs: {state_dir / 'runs' / run.id}")
            print()
            rows = [
                [
                    task["id"],
                    task["status"],
                    str(task["attempts"]),
                    f"{task['duration']:.2f}s" if task["duration"] is not None else "-",
                    task["error"] or "",
                ]
                for task in detail["tasks"]
            ]
            print(_table(["TASK", "STATUS", "ATTEMPTS", "DURATION", "ERROR"], rows))
            return EXIT_OK

        runs = store.list_runs(args.limit)
        if args.json:
            print(json.dumps([_run_as_dict(store, run) for run in runs], indent=2))
            return EXIT_OK
        if not runs:
            print(f"No runs recorded in {state_dir}.")
            return EXIT_OK
        rows = []
        for run in runs:
            counts = Counter(task.status for task in store.get_tasks(run.id))
            done = counts[Status.SUCCESS] + counts[Status.SKIPPED]
            rows.append([
                run.id,
                run.workflow_name,
                run.status,
                _short_time(run.created_at),
                f"{done}/{sum(counts.values())} done, {counts[Status.FAILED]} failed",
            ])
        print(_table(["RUN ID", "WORKFLOW", "STATUS", "CREATED (UTC)", "TASKS"], rows))
    return EXIT_OK


def cmd_schedule(args: argparse.Namespace) -> int:
    """Run a workflow repeatedly on an interval or cron schedule (foreground)."""
    workflow = load_workflow(args.workflow)
    if args.every or args.cron:
        trigger = make_trigger(every=args.every, cron=args.cron)
    elif workflow.schedule:
        trigger = make_trigger(every=workflow.schedule.get("every"), cron=workflow.schedule.get("cron"))
    else:
        raise FlowrunnerError("no schedule given: use --every / --cron or add a 'schedule' block to the workflow")
    params = parse_params(args.param)
    failures = 0

    with _open_store(args) as store:
        engine = Engine(store, _state_dir(args), console=None if args.quiet else sys.stdout,
                        max_parallel=args.max_parallel)

        def job() -> None:
            nonlocal failures
            # Re-read the file on every tick so edits apply without a restart.
            summary = engine.run(load_workflow(args.workflow), params)
            _print_summary(summary)
            failures += 0 if summary.ok else 1

        def announce(next_time: datetime) -> None:
            print(f"Next run at {next_time:%Y-%m-%d %H:%M:%S}", flush=True)

        print(f"Scheduling {workflow.name} ({trigger.describe()}); press Ctrl+C to stop.", flush=True)
        total = Scheduler(trigger, job, max_runs=args.max_runs, on_wait=announce).run()
    print(f"Scheduler stopped after {total} run(s), {failures} failed.")
    return EXIT_OK if failures == 0 else EXIT_RUN_FAILED


# -- argument parsing -------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argument parser."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", metavar="DIR",
                        help="where run state and logs live (default: $FLOWRUNNER_HOME or ./.flowrunner)")

    execution = argparse.ArgumentParser(add_help=False)
    execution.add_argument("-p", "--param", action="append", metavar="KEY=VALUE",
                           help="set a run parameter (repeatable; values are parsed as JSON when possible)")
    execution.add_argument("--max-parallel", type=int, metavar="N", help="maximum number of tasks running at once")
    execution.add_argument("-q", "--quiet", action="store_true", help="do not print per-task progress")

    parser = argparse.ArgumentParser(prog="flowrunner", description="A lightweight YAML workflow automation engine.")
    parser.add_argument("--version", action="version", version=f"flowrunner {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    validate = commands.add_parser("validate", help="check a workflow file and print its execution plan")
    validate.add_argument("workflow", help="path to a workflow YAML file")
    validate.set_defaults(handler=cmd_validate)

    run = commands.add_parser("run", parents=[common, execution], help="run a workflow once")
    run.add_argument("workflow", help="path to a workflow YAML file")
    run.set_defaults(handler=cmd_run)

    status = commands.add_parser("status", parents=[common], help="list recent runs or show one run")
    status.add_argument("run_id", nargs="?", help="run id (or unique prefix) to show in detail")
    status.add_argument("-n", "--limit", type=int, default=20, help="number of runs to list (default: 20)")
    status.add_argument("--json", action="store_true", help="print machine-readable JSON")
    status.set_defaults(handler=cmd_status)

    resume = commands.add_parser("resume", parents=[common, execution],
                                 help="continue a failed run from the tasks that did not succeed")
    resume.add_argument("run_id", help="run id (or unique prefix) to resume")
    resume.set_defaults(handler=cmd_resume)

    schedule = commands.add_parser("schedule", parents=[common, execution],
                                   help="run a workflow repeatedly on an interval or cron schedule")
    schedule.add_argument("workflow", help="path to a workflow YAML file")
    timing = schedule.add_mutually_exclusive_group()
    timing.add_argument("--every", metavar="INTERVAL", help="interval such as 30s, 5m or 1h30m")
    timing.add_argument("--cron", metavar="EXPR", help="five-field cron expression, e.g. '*/15 * * * *'")
    schedule.add_argument("--max-runs", type=int, metavar="N", help="stop after N runs (default: run until interrupted)")
    schedule.set_defaults(handler=cmd_schedule)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``flowrunner`` console script. Returns the exit code."""
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except FlowrunnerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
