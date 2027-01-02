"""Command-line interface: ``flowrunner validate | run | status | logs | resume | schedule | prune``."""

from __future__ import annotations

import argparse
import errno
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowrunner import __version__
from flowrunner.api import INTERRUPTED, SCHEMA_VERSION, is_interrupted, run_report
from flowrunner.dag import execution_levels
from flowrunner.engine import DEFAULT_MAX_PARALLEL, Engine, RunSummary
from flowrunner.errors import FlowrunnerError, RunLockedError, WorkflowError
from flowrunner.loader import load_workflow
from flowrunner.locks import RunLock, is_locked
from flowrunner.logs import attempt_sections, read_log, task_log_path
from flowrunner.models import Status, param_name_problems
from flowrunner.schedule import Scheduler, make_trigger, parse_interval
from flowrunner.store import Store, TaskRecord

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

#: What ``engine.new_run_id`` returns.
_RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")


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
        except (ValueError, RecursionError):
            params[key] = raw
    problems = param_name_problems(params)
    if problems:
        raise FlowrunnerError("invalid --param: " + "; ".join(problems))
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
    try:
        print(f"Run {summary.run_id}: {summary.status} ({parts}) in {summary.duration:.2f}s")
        if not summary.ok:
            print(f"Inspect with: flowrunner status {summary.run_id}")
            print(f"Resume with:  flowrunner resume {summary.run_id}")
        sys.stdout.flush()
    except OSError:  # nobody reads stdout any more; the exit code still tells the outcome
        _discard_stdout()


def _discard_stdout() -> None:
    """Send further output nowhere, so that a closed pipe is not reported again at exit."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)


def _reader_is_gone(exc: OSError) -> bool:
    """Return whether ``exc`` says that nobody reads standard output any more.

    Windows reports a closed pipe as "Invalid argument", which can mean anything
    else too. What could not be written then is still waiting to be written, so
    another attempt fails as well.
    """
    if isinstance(exc, BrokenPipeError):
        return True
    if os.name != "nt" or exc.errno != errno.EINVAL or exc.filename is not None:
        return False
    try:
        sys.stdout.flush()
    except OSError:
        return True
    return False


@contextmanager
def _terminate_like_ctrl_c() -> Iterator[None]:
    """Treat SIGTERM and SIGHUP like Ctrl+C while a workflow is being executed.

    Tasks run in process groups of their own. If the engine simply died, as it
    does by default, they would carry on without anybody recording the result.
    Signals that are ignored (``nohup``) stay ignored.

    SIGBREAK is Ctrl+Break on Windows. It is also the one signal another
    program can send there to stop a run it started (``CTRL_BREAK_EVENT`` to a
    process created with ``CREATE_NEW_PROCESS_GROUP``); ``terminate()`` kills
    without warning on Windows.
    """
    changed = []
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
            number = getattr(signal, name, None)  # no SIGHUP on Windows, SIGBREAK only there
            if number is not None and signal.getsignal(number) == signal.SIG_DFL:
                signal.signal(number, signal.default_int_handler)
                changed.append(number)
    try:
        yield
    finally:
        for number in changed:
            signal.signal(number, signal.SIG_DFL)


# -- commands ---------------------------------------------------------------


def _print_json(data: Any) -> None:
    """Write one JSON document to standard output: the only thing a ``--json`` command prints there."""
    print(json.dumps(data, indent=2))
    sys.stdout.flush()


def cmd_validate(args: argparse.Namespace) -> int:
    """Validate a workflow file and print its execution plan."""
    try:
        workflow = load_workflow(args.workflow)
    except WorkflowError as exc:
        if args.json:  # the problems as data too; the message still goes to stderr
            _print_json({"schema_version": SCHEMA_VERSION, "valid": False, "path": str(args.workflow),
                         "problems": exc.problems})
        raise
    levels = execution_levels(workflow.graph)
    parallel = workflow.max_parallel or DEFAULT_MAX_PARALLEL
    if args.json:
        _print_json({
            "schema_version": SCHEMA_VERSION,
            "valid": True,
            "path": str(workflow.path),
            "workflow": workflow.name,
            "max_parallel": parallel,
            "schedule": workflow.schedule,
            "params": workflow.params,
            "levels": levels,
            "tasks": [
                {
                    "id": task.id,
                    "kind": task.kind,
                    "needs": list(task.needs),
                    "trigger": task.trigger,
                    "background": task.background,
                    "capture": task.capture,
                    "produces": list(task.produces),
                    "ok_exit_codes": list(task.ok_exit_codes),
                }
                for task in workflow.tasks.values()
            ],
        })
        return EXIT_OK
    print(f"OK: {workflow.name} ({args.workflow})")
    print(f"  {len(workflow.tasks)} task(s) in {len(levels)} level(s), max_parallel={parallel}")
    for index, level in enumerate(levels, start=1):
        print(f"  level {index}: {', '.join(level)}")
    if workflow.schedule:
        key, value = next(iter(workflow.schedule.items()))
        print(f"  schedule: {key} {value}")
    return EXIT_OK


def _console(args: argparse.Namespace) -> Any:
    """Where per-task progress goes: stdout, stderr with ``--json``, nowhere with ``--quiet``."""
    if args.quiet:
        return None
    return sys.stderr if getattr(args, "json", False) else sys.stdout


def _execute(args: argparse.Namespace, store: Store, engine: Engine, start: Any) -> int:
    """Run ``start`` (a run or a resume) and print its result as text or JSON.

    With ``--json`` the run report is also printed when the run was
    interrupted, so that the caller learns the id of the run it can resume.
    """
    try:
        summary: RunSummary = start()
    except KeyboardInterrupt:
        if args.json and engine.last_run_id is not None:
            _print_json(run_report(store, store.get_run(engine.last_run_id), _state_dir(args)))
        raise
    if args.json:
        _print_json(run_report(store, store.get_run(summary.run_id), _state_dir(args)))
    else:
        _print_summary(summary)
    return EXIT_OK if summary.ok else EXIT_RUN_FAILED


def cmd_run(args: argparse.Namespace) -> int:
    """Run a workflow once."""
    workflow = load_workflow(args.workflow)
    params = parse_params(args.param)
    with _open_store(args) as store:
        engine = Engine(store, _state_dir(args), console=_console(args), max_parallel=args.max_parallel)
        return _execute(args, store, engine, lambda: engine.run(workflow, params))


def cmd_resume(args: argparse.Namespace) -> int:
    """Resume a failed or interrupted run."""
    params = parse_params(args.param)
    with _open_store(args) as store:
        engine = Engine(store, _state_dir(args), console=_console(args), max_parallel=args.max_parallel)
        return _execute(args, store, engine, lambda: engine.resume(args.run_id, params=params))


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
            detail = run_report(store, run, state_dir)
            if args.json:
                print(json.dumps(detail, indent=2))
                return EXIT_OK
            print(f"Run {run.id}  workflow={run.workflow_name}  status={detail['status']}  resumes={run.resumes}")
            print(f"  created {_short_time(run.created_at)} UTC, finished {_short_time(run.finished_at)} UTC")
            if detail["status"] == INTERRUPTED:
                print(f"  the process that executed this run is gone; continue with: flowrunner resume {run.id}")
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
            print(json.dumps([run_report(store, run, state_dir) for run in runs], indent=2))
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
                INTERRUPTED if is_interrupted(state_dir, run) else run.status,
                _short_time(run.created_at),
                f"{done}/{sum(counts.values())} done, {counts[Status.FAILED]} failed",
            ])
        print(_table(["RUN ID", "WORKFLOW", "STATUS", "CREATED (UTC)", "TASKS"], rows))
    return EXIT_OK


def _print_task_log(task: TaskRecord, path: Path, attempt: int | None) -> None:
    """Print the stored output of one task, or only of one of its latest attempts."""
    if not path.exists():
        if attempt is not None:
            raise FlowrunnerError(f"task '{task.task_id}' has no log (status: {task.status})")
        print(f"(no log, status: {task.status})")
        return
    section = None
    if attempt is not None:
        sections = attempt_sections(path)
        latest = max((entry.resume for entry in sections), default=0)
        matching = [entry for entry in sections if entry.resume == latest and entry.attempt == attempt]
        if not matching:
            count = sum(entry.resume == latest for entry in sections)
            raise FlowrunnerError(f"task '{task.task_id}' has {count} attempt(s), there is no attempt {attempt}")
        section = matching[-1]
    for line in read_log(path, section):
        print(line)


def cmd_logs(args: argparse.Namespace) -> int:
    """Print the stored output of one task, or of every task of a run."""
    state_dir = _state_dir(args)
    if args.attempt is not None and args.task is None:
        raise FlowrunnerError("--attempt needs a TASK")
    if not (state_dir / "flowrunner.db").exists():
        raise FlowrunnerError(f"no run state found in {state_dir}")
    with _open_store(args) as store:
        run = store.get_run(args.run_id)
        tasks = store.get_tasks(run.id)
    run_dir = state_dir / "runs" / run.id

    if args.task is not None:
        # Only ids recorded for the run are turned into a path, never the argument itself.
        for task in tasks:
            if task.task_id == args.task:
                _print_task_log(task, task_log_path(run_dir, task.task_id), args.attempt)
                return EXIT_OK
        known = ", ".join(task.task_id for task in tasks)
        raise FlowrunnerError(f"run {run.id} has no task '{args.task}' (tasks: {known})")

    for index, task in enumerate(tasks):
        if index:
            print()
        print(f"==> {task.task_id} <==")
        _print_task_log(task, task_log_path(run_dir, task.task_id), None)
    return EXIT_OK


def cmd_schedule(args: argparse.Namespace) -> int:
    """Run a workflow repeatedly on an interval or cron schedule (foreground)."""
    workflow = load_workflow(args.workflow)
    from_file = args.every is None and args.cron is None
    if not from_file:
        trigger = make_trigger(every=args.every, cron=args.cron)
    elif workflow.schedule:
        trigger = make_trigger(every=workflow.schedule.get("every"), cron=workflow.schedule.get("cron"))
    else:
        raise FlowrunnerError("no schedule given: use --every / --cron or add a 'schedule' block to the workflow")
    params = parse_params(args.param)
    problems = param_name_problems({**workflow.params, **params})
    if problems:
        raise FlowrunnerError("; ".join(problems))
    failures = 0

    with _open_store(args) as store:
        engine = Engine(store, _state_dir(args), console=None if args.quiet else sys.stdout,
                        max_parallel=args.max_parallel)

        def job() -> None:
            nonlocal failures
            # Re-read the file on every tick so edits apply without a restart.
            try:
                current = load_workflow(args.workflow)
            except WorkflowError as exc:  # e.g. half-saved; the next tick may find it repaired
                print(f"error: run not started: {exc}", file=sys.stderr, flush=True)
                failures += 1
                return
            if from_file and current.schedule:
                edited = make_trigger(every=current.schedule.get("every"), cron=current.schedule.get("cron"))
                if edited != scheduler.trigger:
                    scheduler.trigger = edited
                    print(f"The schedule in the workflow file is now {edited.describe()}.", flush=True)
            # One bad tick (a full disk, a locked database, a bug) must not end a
            # scheduler that is meant to run for months. Ctrl+C is not an Exception.
            try:
                summary = engine.run(current, params)
            except FlowrunnerError as exc:
                print(f"error: run failed: {exc}", file=sys.stderr, flush=True)
                failures += 1
                return
            except Exception as exc:
                print(f"error: run failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                failures += 1
                return
            _print_summary(summary)
            failures += 0 if summary.ok else 1

        def announce(next_time: datetime) -> None:
            print(f"Next run at {next_time:%Y-%m-%d %H:%M:%S}", flush=True)

        print(f"Scheduling {workflow.name} ({trigger.describe()}); press Ctrl+C to stop.", flush=True)
        scheduler = Scheduler(trigger, job, max_runs=args.max_runs, on_wait=announce)
        total = scheduler.run()
    print(f"Scheduler stopped after {total} run(s), {failures} failed.")
    return EXIT_OK if failures == 0 else EXIT_RUN_FAILED


def _removable_run_dir(state_dir: Path, run_id: str) -> Path | None:
    """Return the directory of a run, or None if the id is not a plain directory name."""
    if not run_id or run_id in (".", "..") or any(mark in run_id for mark in ("/", "\\", "\0", ":")):
        return None
    return state_dir / "runs" / run_id


def _remove_run_files(run_dir: Path) -> None:
    """Delete what is in the directory of a run, except for the lock file, which the caller holds."""
    if run_dir.resolve() != run_dir.parent.resolve() / run_dir.name:
        run_dir.unlink()  # a link: remove it, never what it points to
        return
    for path in list(run_dir.iterdir()):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.name != "run.lock":
            path.unlink()


def _remove_empty_run_dirs(state_dir: Path, store: Store) -> None:
    """Delete the directories of runs that are gone from the database, if nothing but a lock file is left in them.

    That is what a prune leaves behind when it is killed after it deleted the
    row of a run. Anything else without a row may be a run that starts at this
    moment, or belong to somebody, so it stays.
    """
    an_hour_ago = time.time() - 3600
    known = {run.id for run in store.list_runs(limit=None)}
    for run_dir in (state_dir / "runs").glob("*"):
        if run_dir.name in known or not _RUN_ID.fullmatch(run_dir.name):
            continue
        lock_path = run_dir / "run.lock"
        try:
            if run_dir.stat().st_mtime > an_hour_ago or any(path != lock_path for path in run_dir.iterdir()):
                continue
            if is_locked(lock_path):
                continue
            lock_path.unlink(missing_ok=True)
            run_dir.rmdir()
        except OSError:
            pass  # the next prune tries again


def cmd_prune(args: argparse.Namespace) -> int:
    """Delete old runs: their rows in the database and their log directories."""
    state_dir = _state_dir(args)
    if not (state_dir / "flowrunner.db").exists():
        if args.json:
            _print_json({"schema_version": SCHEMA_VERSION, "dry_run": args.dry_run, "removed": [], "skipped": [],
                         "kept": 0, "problems": []})
        else:
            print(f"No runs recorded in {state_dir}.")
        return EXIT_OK
    cutoff = None
    if args.older_than is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=parse_interval(args.older_than))

    removed: list[str] = []
    skipped: list[str] = []
    problems: list[str] = []
    with _open_store(args) as store:
        runs = store.list_runs(limit=None)  # newest first
        if cutoff is None:
            candidates = runs[args.keep:]
        else:
            candidates = [run for run in runs if datetime.fromisoformat(run.created_at) < cutoff]
        for run in candidates:
            run_dir = _removable_run_dir(state_dir, run.id)
            lock_path = run_dir / "run.lock" if run_dir is not None else None
            if args.dry_run:
                (skipped if lock_path is not None and is_locked(lock_path) else removed).append(run.id)
                continue
            # Hold the run lock until the rows are gone, so that a run that is being
            # executed, or resumed at this moment, is never pulled away. The files go
            # first: if this is interrupted or one of them cannot be deleted, the run
            # is still recorded, and the next prune finds it.
            lock = RunLock(lock_path, run.id) if lock_path is not None and lock_path.exists() else None
            try:
                if lock is not None:
                    lock.acquire()
            except RunLockedError:
                skipped.append(run.id)
                continue
            try:
                if run_dir is not None and os.path.lexists(run_dir):
                    _remove_run_files(run_dir)
                store.delete_run(run.id)
            except OSError as exc:
                problems.append(f"{run_dir}: {exc.strerror or exc}")
                continue
            finally:
                if lock is not None:
                    lock.release()  # Windows cannot delete a file that is open
            removed.append(run.id)
            try:
                if run_dir is not None and run_dir.exists():
                    shutil.rmtree(run_dir)
            except OSError as exc:
                problems.append(f"{run_dir}: {exc.strerror or exc}")
        if not args.dry_run:
            _remove_empty_run_dirs(state_dir, store)

    verb = "Would remove" if args.dry_run else "Removed"
    if args.json:
        _print_json({"schema_version": SCHEMA_VERSION, "dry_run": args.dry_run, "removed": removed,
                     "skipped": skipped, "kept": len(runs) - len(removed), "problems": problems})
    else:
        print(f"{verb} {len(removed)} run(s); {len(runs) - len(removed)} kept.")
        for run_id in removed:
            print(f"  {run_id}")
        if skipped:
            print(f"Skipped {len(skipped)} run(s) that are being executed: {', '.join(skipped)}")
    for problem in problems:
        print(f"warning: could not remove {problem}", file=sys.stderr)
    return EXIT_OK


# -- argument parsing -------------------------------------------------------


def _positive_int(text: str) -> int:
    """argparse type: a whole number from 1."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return value


def _non_negative_int(text: str) -> int:
    """argparse type: a whole number from 0."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must not be negative, got {value}")
    return value


def _age(text: str) -> str:
    """argparse type: an age such as ``30d`` or ``12h``."""
    try:
        parse_interval(text)
    except FlowrunnerError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return text


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argument parser."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", metavar="DIR",
                        help="where run state and logs live (default: $FLOWRUNNER_HOME or ./.flowrunner)")

    execution = argparse.ArgumentParser(add_help=False)
    execution.add_argument("-p", "--param", action="append", metavar="KEY=VALUE",
                           help="set a run parameter (repeatable; values are parsed as JSON when possible)")
    execution.add_argument("--max-parallel", type=_positive_int, metavar="N",
                           help="maximum number of tasks running at once")
    execution.add_argument("-q", "--quiet", action="store_true", help="do not print per-task progress")

    as_json = argparse.ArgumentParser(add_help=False)
    as_json.add_argument("--json", action="store_true",
                         help="print the result as JSON on standard output; everything else goes to standard error")

    parser = argparse.ArgumentParser(prog="flowrunner", description="A lightweight YAML workflow automation engine.")
    parser.add_argument("--version", action="version", version=f"flowrunner {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    validate = commands.add_parser("validate", parents=[as_json],
                                   help="check a workflow file and print its execution plan")
    validate.add_argument("workflow", help="path to a workflow YAML file")
    validate.set_defaults(handler=cmd_validate)

    run = commands.add_parser("run", parents=[common, execution, as_json], help="run a workflow once")
    run.add_argument("workflow", help="path to a workflow YAML file")
    run.set_defaults(handler=cmd_run)

    status = commands.add_parser("status", parents=[common], help="list recent runs or show one run")
    status.add_argument("run_id", nargs="?", help="run id (or unique prefix) to show in detail")
    status.add_argument("-n", "--limit", type=_positive_int, default=20, metavar="N",
                        help="number of runs to list (default: 20)")
    status.add_argument("--json", action="store_true", help="print machine-readable JSON")
    status.set_defaults(handler=cmd_status)

    logs = commands.add_parser("logs", parents=[common], help="print the stored output of a run's tasks")
    logs.add_argument("run_id", help="run id (or unique prefix)")
    logs.add_argument("task", nargs="?", metavar="TASK", help="only this task (default: every task of the run)")
    logs.add_argument("--attempt", type=_positive_int, metavar="N",
                      help="only attempt N, counted since the task was last run or resumed (default: all attempts)")
    logs.set_defaults(handler=cmd_logs)

    resume = commands.add_parser("resume", parents=[common, execution, as_json],
                                 help="continue a failed run from the tasks that did not succeed")
    resume.add_argument("run_id", help="run id (or unique prefix) to resume")
    resume.set_defaults(handler=cmd_resume)

    schedule = commands.add_parser("schedule", parents=[common, execution],
                                   help="run a workflow repeatedly on an interval or cron schedule")
    schedule.add_argument("workflow", help="path to a workflow YAML file")
    timing = schedule.add_mutually_exclusive_group()
    timing.add_argument("--every", metavar="INTERVAL", help="interval such as 30s, 5m or 1h30m")
    timing.add_argument("--cron", metavar="EXPR", help="five-field cron expression, e.g. '*/15 * * * *'")
    schedule.add_argument("--max-runs", type=_positive_int, metavar="N",
                          help="stop after N runs (default: run until interrupted)")
    schedule.set_defaults(handler=cmd_schedule)

    prune = commands.add_parser("prune", parents=[common, as_json],
                                help="delete old runs and their logs; runs that are being executed are kept")
    which = prune.add_mutually_exclusive_group(required=True)
    which.add_argument("--keep", type=_non_negative_int, metavar="N", help="keep the N newest runs, delete the rest")
    which.add_argument("--older-than", type=_age, metavar="AGE",
                       help="delete runs created more than AGE ago, e.g. 30d, 12h or 1d12h")
    prune.add_argument("--dry-run", action="store_true", help="only list what would be deleted")
    prune.set_defaults(handler=cmd_prune)
    return parser


def _prepare_output() -> None:
    """Make sure that any task output can be printed.

    A console shows what it can. On Windows a file or a pipe gets the code page
    of the system by default, which lacks most characters, so it gets UTF-8
    unless ``PYTHONIOENCODING`` asks for something else.
    """
    for stream in (sys.stdout, sys.stderr):
        if not isinstance(stream, io.TextIOWrapper):
            continue
        if os.name == "nt" and not stream.isatty() and not os.environ.get("PYTHONIOENCODING"):
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``flowrunner`` console script. Returns the exit code."""
    _prepare_output()
    args = build_parser().parse_args(argv)
    try:
        if args.handler in (cmd_run, cmd_resume, cmd_schedule):
            with _terminate_like_ctrl_c():
                return int(args.handler(args))
        code = int(args.handler(args))
        sys.stdout.flush()
        return code
    except FlowrunnerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except sqlite3.Error as exc:
        print(f"error: state database {_state_dir(args) / 'flowrunner.db'}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        if _reader_is_gone(exc):  # e.g. `flowrunner logs ... | head`
            _discard_stdout()
            return EXIT_RUN_FAILED
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
