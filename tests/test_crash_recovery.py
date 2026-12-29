"""Crash recovery: a run that loses its runner at any point resumes to the same final state.

The work is done by ``crash_harness.py``. A normal test run tries a sample of
the kill points, so that it stays quick on every platform. Set
``FLOWRUNNER_CRASH_FULL=1`` to try all of them, as one CI job does; that takes
a few minutes. ``python tests/crash_harness.py`` prints the full numbers.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import crash_harness
from crash_harness import Report

FULL = os.environ.get("FLOWRUNNER_CRASH_FULL") == "1"


def check(report: Report, at_least: int) -> None:
    details = "\n".join(f"{outcome.label}\n    " + "\n    ".join(outcome.problems) for outcome in report.failures)
    assert not report.failures, f"{len(report.failures)} of {report.tried} kill points failed:\n{details}"
    assert report.tried >= at_least  # the loops did run


@pytest.mark.parametrize("name", sorted(crash_harness.WORKFLOWS))
def test_the_reference_runs_end_as_designed(tmp_path: Path, name: str) -> None:
    state, steps, _ = crash_harness.reference(tmp_path, crash_harness.WORKFLOWS[name])
    statuses = {task: record["status"] for task, record in state["tasks"].items()}
    common = {"extract": "success", "left": "success", "right": "success", "optional": "skipped",
              "cleanup": "success"}
    if name == "ok":
        assert state["status"] == "success"
        assert statuses == {**common, "merge": "success", "publish": "success", "alert": "skipped"}
    else:
        assert state["status"] == "failed"
        assert statuses == {**common, "merge": "failed", "publish": "upstream_failed", "alert": "success"}
    assert state["tasks"]["right"]["attempts"] == 2
    assert steps > 20


@pytest.mark.parametrize("name", sorted(crash_harness.WORKFLOWS))
def test_a_run_killed_at_any_step_resumes_to_the_same_state(tmp_path: Path, name: str) -> None:
    report = crash_harness.kill_at_every_step(tmp_path, name, stride=1 if FULL else 5)
    check(report, at_least=report.steps if FULL else 6)


@pytest.mark.parametrize("name", sorted(crash_harness.WORKFLOWS))
def test_a_resume_killed_at_any_step_can_be_resumed_again(tmp_path: Path, name: str) -> None:
    if FULL:
        report = crash_harness.kill_the_resume_too(tmp_path, name, crash_harness.FIRST_KILLS)
        check(report, at_least=30)
    else:
        report = crash_harness.kill_the_resume_too(tmp_path, name, [20], stride=6)
        check(report, at_least=3)


@pytest.mark.parametrize("name", sorted(crash_harness.WORKFLOWS))
def test_a_run_killed_from_outside_resumes_to_the_same_state(tmp_path: Path, name: str) -> None:
    report = crash_harness.kill_after_delays(tmp_path, name, crash_harness.DELAYED_KILLS if FULL else 4)
    check(report, at_least=4)


def test_the_harness_notices_a_wrong_final_state(tmp_path: Path) -> None:
    """The comparison is not vacuous: a changed output, status or file is reported."""
    expected, _, _ = crash_harness.reference(tmp_path, crash_harness.WORKFLOW_OK)
    assert crash_harness.compare(tmp_path, expected) == []
    wrong = {**expected, "status": "failed", "tasks": {**expected["tasks"]}, "files": {**expected["files"]}}
    wrong["tasks"]["merge"] = {**expected["tasks"]["merge"], "output": {"value": 12, "seen": []}}
    wrong["files"]["left.json"] = "{}"
    problems = crash_harness.compare(tmp_path, wrong)
    assert len(problems) == 3
    assert any(problem.startswith("status:") for problem in problems)
    assert any(problem.startswith("task merge:") for problem in problems)
    assert any(problem.startswith("files:") for problem in problems)
