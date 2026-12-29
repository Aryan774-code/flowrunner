"""Crash recovery harness: kill the runner at every step, resume, compare.

For one workflow the harness

1. runs it without interruption and records the final state,
2. for every step N of that run (see ``crash_runner.py``) starts a fresh copy,
   lets the runner die at step N, resumes with the ordinary command line, and
   compares the final state with the uninterrupted one,
3. optionally kills the *resume* as well, at each of its steps, and resumes again,
4. kills a number of runs from outside after a delay (``Popen.kill``), which
   also lands in the middle of a write.

"Final state" is the run status, and per task its status, attempts, exit
code, error and output, plus every file the steps wrote. A kept task must not
have been executed again by the resume.

Run it directly for the numbers quoted in the README::

    python tests/crash_harness.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from flowrunner.logs import read_events
from flowrunner.models import Status
from flowrunner.store import Store

RUNNER = str(Path(__file__).with_name("crash_runner.py"))
TIMEOUT = 120

STEPS = '''
"""Steps for the crash recovery harness. Every step can be repeated safely."""
import json
import os
import time
from pathlib import Path


def _record(context):
    Path("calls").mkdir(exist_ok=True)
    with open(Path("calls") / context["task"], "a", encoding="utf-8") as handle:
        handle.write(f"{context['run_id']} attempt {context['attempt']}\\n")


def _write(value, context):
    inputs = {name: output for name, output in sorted(context["outputs"].items())}
    Path("out").mkdir(exist_ok=True)
    target = Path("out") / f"{context['task']}.json"
    # Written beside the target and moved into place, so a repeated step never leaves half a file.
    scratch = target.with_suffix(f".{os.getpid()}.tmp")
    scratch.write_text(json.dumps({"value": value, "inputs": inputs}, sort_keys=True), encoding="utf-8")
    for attempt in range(50):
        try:
            os.replace(scratch, target)
            break
        except PermissionError:  # Windows: a copy of this step left by a killed runner has the file open
            if attempt == 49:
                raise
            time.sleep(0.05)
    return {"value": value, "seen": sorted(inputs)}


def produce(value, context):
    """Write a file derived from the upstream outputs and return a value."""
    _record(context)
    return _write(value, context)


def flaky(value, context):
    """Fail on the first attempt of every run or resume."""
    _record(context)
    if context["attempt"] < 2:
        raise RuntimeError("first attempt always fails")
    return _write(value, context)


def broken(context):
    _record(context)
    raise RuntimeError("this step never works")


def note(context):
    """What a clean-up or alert step sees."""
    _record(context)
    return {"statuses": dict(sorted(context["statuses"].items()))}
'''

_SHELL = json.dumps([sys.executable, "-c", "import os; print('published by', os.environ['FLOWRUNNER_TASK'])"])

#: Eight tasks: a fan-out, a retried step, two kinds of skip, a shell step and a clean-up.
WORKFLOW_OK = f"""
name: crash_ok
max_parallel: 3
params: {{threshold: 2, extra: false}}
tasks:
  extract: {{python: "crash_steps:produce", args: {{value: 5}}}}
  left: {{needs: extract, python: "crash_steps:produce", args: {{value: 7}}}}
  right: {{needs: extract, python: "crash_steps:flaky", args: {{value: 9}}, retries: 2, retry_delay: 0}}
  optional: {{needs: extract, python: "crash_steps:produce", args: {{value: 1}}, when: params.extra}}
  merge:
    needs: [left, right, optional]
    python: "crash_steps:produce"
    args: {{value: 11}}
    when: tasks.left.output.value > params.threshold
  publish: {{needs: merge, shell: {_SHELL}}}
  alert: {{needs: publish, trigger: on_failure, python: "crash_steps:note"}}
  cleanup: {{needs: publish, trigger: always, python: "crash_steps:note"}}
"""

#: The same shape, but `merge` never works: the run ends failed, with an alert.
WORKFLOW_FAILING = WORKFLOW_OK.replace("name: crash_ok", "name: crash_failing").replace(
    'python: "crash_steps:produce"\n    args: {value: 11}', 'python: "crash_steps:broken"'
)

WORKFLOWS = {"ok": WORKFLOW_OK, "failing": WORKFLOW_FAILING}


@dataclass
class Outcome:
    """What one kill point led to."""

    label: str
    problems: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.problems


@dataclass
class Report:
    """Every kill point tried for one workflow."""

    workflow: str
    steps: int
    outcomes: list[Outcome] = field(default_factory=list)

    @property
    def tried(self) -> int:
        return len(self.outcomes)

    @property
    def passed(self) -> int:
        return sum(outcome.passed for outcome in self.outcomes)

    @property
    def failures(self) -> list[Outcome]:
        return [outcome for outcome in self.outcomes if not outcome.passed]


def make_project(root: Path, workflow: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "crash_steps.py").write_text(STEPS, encoding="utf-8")
    (root / "workflow.yml").write_text(workflow, encoding="utf-8")
    return root


def start(root: Path, *argv: str, kill_at: int | None = None, count_file: Path | None = None) -> "subprocess.Popen[str]":
    env = dict(os.environ)
    env.pop("FLOWRUNNER_CRASH_AT", None)
    env.pop("FLOWRUNNER_CRASH_COUNT", None)
    if kill_at is not None:
        env["FLOWRUNNER_CRASH_AT"] = str(kill_at)
    if count_file is not None:
        env["FLOWRUNNER_CRASH_COUNT"] = str(count_file)
    return subprocess.Popen(
        [sys.executable, RUNNER, *argv, "--quiet", "--state-dir", str(root / ".flowrunner")],
        cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )


def finish(process: "subprocess.Popen[str]") -> tuple[int, str]:
    out, err = process.communicate(timeout=TIMEOUT)
    return process.returncode, out + err


def was_killed(code: int) -> bool:
    return code < 0 or code == 70


def calls(root: Path) -> dict[str, int]:
    """How often every step has been started."""
    folder = root / "calls"
    if not folder.is_dir():
        return {}
    return {path.name: len(path.read_text(encoding="utf-8").splitlines()) for path in sorted(folder.iterdir())}


#: Seconds without a new call before the tasks of a dead runner are taken to have ended.
#: Longer on Windows, where an interpreter takes much longer to start.
QUIET = 1.5 if os.name == "nt" else 0.3


def wait_for_orphans(root: Path, seconds: float = QUIET) -> None:
    """Give the tasks a dead runner left behind a moment to end.

    They are short, and this is only a courtesy. A resume that overlaps with
    one is still correct: the steps replace their files atomically, and a task
    that was running when the runner died is repeated by the resume anyway, so
    it is not among the kept tasks whose call counts are compared.
    """
    before = calls(root)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(0.05)
        now = calls(root)
        if now != before:
            before, deadline = now, time.monotonic() + seconds


def final_state(root: Path) -> dict[str, Any]:
    """Everything that should be the same after an interrupted and an uninterrupted run."""
    with Store(root / ".flowrunner" / "flowrunner.db") as store:
        runs = store.list_runs(limit=None)
        state: dict[str, Any] = {"runs": len(runs)}
        if runs:
            state["status"] = runs[0].status
            state["params"] = runs[0].params
            state["tasks"] = {
                task.task_id: {"status": task.status, "attempts": task.attempts, "exit_code": task.exit_code,
                               "error": task.error, "output": task.output}
                for task in store.get_tasks(runs[0].id)
            }
    out = root / "out"
    state["files"] = {
        path.name: path.read_text(encoding="utf-8")
        for path in (sorted(out.iterdir()) if out.is_dir() else [])
        if path.suffix == ".json"
    }
    return state


def run_id_of(root: Path) -> str | None:
    database = root / ".flowrunner" / "flowrunner.db"
    if not database.exists():
        return None
    with Store(database) as store:
        runs = store.list_runs(limit=None)
    return runs[0].id if runs else None


def reference(root: Path, workflow: str) -> tuple[dict[str, Any], int, float]:
    """Run without interruption. Returns the final state, the number of steps and the duration."""
    make_project(root, workflow)
    count_file = root / "steps.count"
    started = time.monotonic()
    code, output = finish(start(root, "run", "workflow.yml", count_file=count_file))
    duration = time.monotonic() - started
    assert code in (0, 1), output
    return final_state(root), int(count_file.read_text(encoding="utf-8")), duration


def recover(root: Path, expected: dict[str, Any], *, resume_kill_at: int | None = None) -> list[str]:
    """Resume whatever the dead runner left in ``root`` and list what differs from ``expected``.

    With ``resume_kill_at`` the first resume is killed at that step and a second one finishes.
    """
    problems: list[str] = []
    wait_for_orphans(root)
    run_id = run_id_of(root)
    if run_id is None:
        # Killed before the run was recorded: there is nothing to resume, so it is started again.
        code, output = finish(start(root, "run", "workflow.yml"))
        if code not in (0, 1):
            problems.append(f"a new run after the kill ended with exit code {code}: {output.strip()}")
        return problems + compare(root, expected)

    with Store(root / ".flowrunner" / "flowrunner.db") as store:
        already_done = store.get_run(run_id).status == Status.SUCCESS
    if already_done:
        return compare(root, expected)

    if resume_kill_at is not None:
        code, output = finish(start(root, "resume", run_id, kill_at=resume_kill_at))
        if not was_killed(code):  # the resume has fewer steps than that; it simply finished
            if code not in (0, 1):
                problems.append(f"resume ended with exit code {code}: {output.strip()}")
            return problems + compare(root, expected)
        wait_for_orphans(root)
        with Store(root / ".flowrunner" / "flowrunner.db") as store:
            if store.get_run(run_id).status == Status.SUCCESS:
                return compare(root, expected)

    before = calls(root)
    code, output = finish(start(root, "resume", run_id))
    if code not in (0, 1):
        problems.append(f"resume ended with exit code {code}: {output.strip()}")
        return problems
    problems += compare(root, expected)

    # A task the resume kept must not have been executed again.
    events = read_events(root / ".flowrunner" / "runs" / run_id / "events.jsonl")
    resumed = [event for event in events if event["event"] == "run_resumed"]
    if not resumed:
        problems.append("the resume logged no run_resumed event")
        return problems
    repeated = set(resumed[-1]["rerun"])
    position = events.index(resumed[-1])
    for event in events[position:]:
        if event["event"] == "tasks_reset":
            repeated.update(event["rerun"])
    after = calls(root)
    for task, count in before.items():
        if task not in repeated and after.get(task) != count:
            problems.append(f"task {task} was kept by the resume but ran again ({count} -> {after.get(task)} calls)")
    return problems


def compare(root: Path, expected: dict[str, Any]) -> list[str]:
    actual = final_state(root)
    problems = []
    for key in sorted(set(expected) | set(actual)):
        if key == "tasks":
            continue
        if expected.get(key) != actual.get(key):
            problems.append(f"{key}: expected {expected.get(key)!r}, got {actual.get(key)!r}")
    for task in sorted(set(expected.get("tasks", {})) | set(actual.get("tasks", {}))):
        want, got = expected.get("tasks", {}).get(task), actual.get("tasks", {}).get(task)
        if want != got:
            problems.append(f"task {task}: expected {want!r}, got {got!r}")
    # The event log must still be readable line by line.
    run_id = run_id_of(root)
    if run_id is not None:
        log = root / ".flowrunner" / "runs" / run_id / "events.jsonl"
        for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), start=1):
            try:
                json.loads(line)
            except ValueError:
                problems.append(f"events.jsonl line {number} is not JSON: {line[:60]!r}")
    return problems


def kill_at_every_step(base: Path, name: str, *, stride: int = 1) -> Report:
    """Kill the first run at step 1, 1 + stride, ... and resume."""
    workflow = WORKFLOWS[name]
    expected, steps, _ = reference(base / "reference", workflow)
    report = Report(name, steps)
    for step in range(1, steps + 1, stride):
        root = make_project(base / f"step-{step}", workflow)
        code, output = finish(start(root, "run", "workflow.yml", kill_at=step))
        outcome = Outcome(f"{name}: killed at step {step} of {steps}")
        if not was_killed(code):
            outcome.problems.append(f"the runner was not killed (exit code {code}): {output.strip()}")
        else:
            outcome.problems += recover(root, expected)
        report.outcomes.append(outcome)
    return report


def kill_the_resume_too(base: Path, name: str, first_kills: list[int], *, stride: int = 1) -> Report:
    """Kill the run at each of ``first_kills``, then the resume at each of its steps, then resume again."""
    workflow = WORKFLOWS[name]
    expected, steps, _ = reference(base / "reference", workflow)
    report = Report(name, steps)
    for first in first_kills:
        for second in range(1, 10 * steps, stride):
            root = make_project(base / f"step-{first}-{second}", workflow)
            code, _ = finish(start(root, "run", "workflow.yml", kill_at=first))
            assert was_killed(code)
            wait_for_orphans(root)
            run_id = run_id_of(root)
            assert run_id is not None, "choose first kills after the run has been recorded"
            # Find out whether the resume gets as far as step `second` at all.
            probe = make_project(base / f"probe-{first}-{second}", workflow)
            finish(start(probe, "run", "workflow.yml", kill_at=first))
            wait_for_orphans(probe)
            probe_id = run_id_of(probe)
            assert probe_id is not None
            probe_code, _ = finish(start(probe, "resume", probe_id, kill_at=second))
            if not was_killed(probe_code):
                break
            outcome = Outcome(f"{name}: killed at step {first}, resume killed at its step {second}")
            outcome.problems += recover(root, expected, resume_kill_at=second)
            report.outcomes.append(outcome)
    return report


def kill_after_delays(base: Path, name: str, count: int) -> Report:
    """Kill the runner from outside at ``count`` moments spread over the length of a run."""
    workflow = WORKFLOWS[name]
    expected, steps, duration = reference(base / "reference", workflow)
    report = Report(name, steps)
    for index in range(count):
        delay = duration * (index + 0.5) / count
        root = make_project(base / f"delay-{index}", workflow)
        process = start(root, "run", "workflow.yml")
        try:
            process.wait(timeout=delay)
        except subprocess.TimeoutExpired:
            process.kill()  # SIGKILL, or TerminateProcess on Windows
        finish(process)
        outcome = Outcome(f"{name}: killed from outside after {delay:.2f}s of about {duration:.2f}s")
        outcome.problems += recover(root, expected)
        report.outcomes.append(outcome)
    return report


#: Where the run is killed before the resume is killed too: early, in the middle, late.
FIRST_KILLS = [8, 20, 32]
#: How many runs are killed from outside.
DELAYED_KILLS = 20


def main() -> int:
    total = passed = 0
    with tempfile.TemporaryDirectory(prefix="flowrunner-crash-", ignore_cleanup_errors=True) as folder:
        base = Path(folder)
        for name in WORKFLOWS:
            reports = {
                "killed at every step of the run": kill_at_every_step(base / name / "run", name),
                "run killed, then the resume killed at every step": kill_the_resume_too(
                    base / name / "resume", name, first_kills=FIRST_KILLS),
                "killed from outside after a delay": kill_after_delays(base / name / "delay", name, DELAYED_KILLS),
            }
            for label, report in reports.items():
                print(f"{name:8} {label}: {report.passed}/{report.tried} passed ({report.steps} steps in a run)")
                for outcome in report.failures:
                    print(f"  FAILED {outcome.label}")
                    for problem in outcome.problems:
                        print(f"    {problem}")
                total += report.tried
                passed += report.passed
    print(f"total: {passed}/{total} kill points passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
