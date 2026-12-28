"""Trigger rules: ``all_success``, ``always`` and ``on_failure``."""

from __future__ import annotations

import pytest
import yaml

from conftest import Project
from flowrunner.errors import WorkflowError
from flowrunner.loader import parse_workflow
from flowrunner.models import Status, TriggerRule
from flowrunner.store import tasks_to_rerun

OK = "{python: 'steps:add', args: {a: 1, b: 1}"
FAIL = "{python: 'steps:fail'"


def test_default_trigger_is_all_success() -> None:
    workflow = parse_workflow(yaml.safe_load("tasks: {a: {shell: x}, b: {shell: x, needs: a, trigger: always}}"))
    assert workflow.tasks["a"].trigger == TriggerRule.ALL_SUCCESS
    assert workflow.tasks["b"].trigger == TriggerRule.ALWAYS


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("{shell: x, needs: a, trigger: sometimes}", "'trigger' must be one of all_success, always, on_failure"),
        ("{shell: x, needs: a, trigger: [always]}", "'trigger' must be one of"),
        ("{shell: x, trigger: always}", "'trigger: always' requires 'needs'"),
        ("{shell: x, trigger: on_failure}", "'trigger: on_failure' requires 'needs'"),
    ],
)
def test_invalid_triggers_are_rejected(spec: str, message: str) -> None:
    with pytest.raises(WorkflowError) as excinfo:
        parse_workflow(yaml.safe_load(f"tasks:\n  a: {{shell: x}}\n  b: {spec}\n"))
    assert message in str(excinfo.value)


def test_triggers_after_a_failure_and_the_run_still_fails(project: Project) -> None:
    summary = project.run(
        f"""
        tasks:
          work: {FAIL}}}
          child: {OK}, needs: work}}
          cleanup: {{python: "steps:describe", needs: child, trigger: always}}
          notify: {{python: "steps:describe", needs: child, trigger: on_failure}}
          after_cleanup: {OK}, needs: cleanup}}
        """
    )
    assert summary.tasks == {
        "work": Status.FAILED,
        "child": Status.UPSTREAM_FAILED,
        "cleanup": Status.SUCCESS,
        "notify": Status.SUCCESS,  # 'child' itself did not fail, but was blocked by a failure
        "after_cleanup": Status.SUCCESS,  # the default rule looks at direct dependencies only
    }
    assert not summary.ok
    assert project.store.get_run(summary.run_id).status == Status.FAILED
    assert project.tasks(summary.run_id)["notify"].output["statuses"] == {
        "work": Status.FAILED, "child": Status.UPSTREAM_FAILED,
    }


def test_triggers_when_nothing_failed(project: Project) -> None:
    summary = project.run(
        f"""
        tasks:
          work: {OK}}}
          optional: {FAIL}, when: false}}
          cleanup: {OK}, needs: [work, optional], trigger: always}}
          notify: {FAIL}, needs: [work, optional], trigger: on_failure}}
          last: {OK}, needs: notify}}
        """
    )
    assert summary.ok
    assert summary.tasks == {
        "work": Status.SUCCESS,
        "optional": Status.SKIPPED,
        "cleanup": Status.SUCCESS,
        "notify": Status.SKIPPED,  # a skipped dependency is not a failure
        "last": Status.SUCCESS,  # and a skipped notification does not block
    }
    skipped = [event for event in project.events(summary.run_id) if event.get("trigger") == "on_failure"]
    assert skipped[0]["message"] == "skipped: no dependency failed (trigger: on_failure)"


def test_a_handled_failure_does_not_propagate_past_an_always_task(project: Project) -> None:
    summary = project.run(
        f"""
        tasks:
          work: {FAIL}}}
          cleanup: {OK}, needs: work, trigger: always}}
          notify: {FAIL}, needs: cleanup, trigger: on_failure}}
        """
    )
    assert summary.tasks["notify"] == Status.SKIPPED
    assert not summary.ok


def test_a_failing_cleanup_fails_the_run_and_blocks_its_dependants(project: Project) -> None:
    summary = project.run(
        f"""
        tasks:
          work: {OK}}}
          cleanup: {FAIL}, needs: work, trigger: always}}
          last: {OK}, needs: cleanup}}
        """
    )
    assert not summary.ok
    assert summary.tasks == {"work": Status.SUCCESS, "cleanup": Status.FAILED, "last": Status.UPSTREAM_FAILED}


def test_when_is_evaluated_after_the_trigger(project: Project) -> None:
    summary = project.run(
        f"""
        params: {{alert: false}}
        tasks:
          work: {FAIL}}}
          other: {OK}}}
          muted: {FAIL}, needs: work, trigger: on_failure, when: params.alert}}
          only_if_failed: {OK}, needs: [work, other], trigger: always, when: tasks.work.status == 'failed'}}
          # The trigger already says no, so the broken condition is never looked at.
          not_evaluated: {FAIL}, needs: other, trigger: on_failure, when: tasks.other.output > 'text'}}
        """
    )
    assert summary.tasks == {
        "work": Status.FAILED,
        "other": Status.SUCCESS,
        "muted": Status.SKIPPED,
        "only_if_failed": Status.SUCCESS,
        "not_evaluated": Status.SKIPPED,
    }


def test_cleanup_waits_for_transitive_dependencies(project: Project) -> None:
    # 'join' is blocked as soon as 'fast' fails, while 'slow' is still running.
    summary = project.run(
        f"""
        tasks:
          fast: {FAIL}}}
          slow: {{python: "steps:sleep", args: {{seconds: 0.8}}}}
          join: {OK}, needs: [fast, slow]}}
          cleanup: {{python: "steps:describe", needs: join, trigger: always}}
        """
    )
    assert summary.tasks["cleanup"] == Status.SUCCESS
    assert project.tasks(summary.run_id)["cleanup"].output["statuses"]["slow"] == Status.SUCCESS
    names = [(event["event"], event.get("task")) for event in project.events(summary.run_id)]
    assert names.index(("task_succeeded", "slow")) < names.index(("task_started", "cleanup"))


RESUMABLE = """
tasks:
  setup: {python: "steps:count_call", args: {path: setup.calls}}
  work: {python: "steps:require_file", args: {path: approved.flag}, needs: setup}
  cleanup: {python: "steps:count_call", args: {path: cleanup.calls}, needs: work, trigger: always}
  after: {python: "steps:count_call", args: {path: after.calls}, needs: cleanup}
  notify: {python: "steps:count_call", args: {path: notify.calls}, needs: work, trigger: on_failure}
  setup_cleanup: {python: "steps:count_call", args: {path: setup_cleanup.calls}, needs: setup, trigger: always}
"""


def test_resume_repeats_cleanup_after_the_repeated_work(project: Project) -> None:
    def calls(name: str) -> int:
        return len((project.root / f"{name}.calls").read_text().splitlines())

    failed = project.run(RESUMABLE)
    assert failed.tasks == {
        "setup": "success", "work": "failed", "cleanup": "success", "after": "success", "notify": "success",
        "setup_cleanup": "success",
    }

    again = project.engine().resume(failed.run_id)  # fails for the same reason
    assert not again.ok
    assert (calls("setup"), calls("cleanup"), calls("after"), calls("notify")) == (1, 2, 2, 2)

    (project.root / "approved.flag").write_text("ok", encoding="utf-8")
    fixed = project.engine().resume(failed.run_id)
    assert fixed.ok
    assert fixed.tasks["notify"] == Status.SKIPPED  # it had succeeded, but there is no failure any more
    assert (calls("setup"), calls("cleanup"), calls("after"), calls("notify")) == (1, 3, 3, 2)
    assert calls("setup_cleanup") == 1  # nothing it depends on was repeated


def test_tasks_to_rerun_keeps_successes_below_skipped_tasks() -> None:
    # Without trigger rules the resume behaviour is what it always was.
    workflow = parse_workflow(yaml.safe_load(
        "tasks: {a: {shell: x}, b: {shell: x, needs: a}, c: {shell: x, needs: b}, d: {shell: x, needs: a}}"
    ))
    previous = {"a": Status.SKIPPED, "b": Status.SUCCESS, "c": Status.SUCCESS, "d": Status.FAILED}
    assert tasks_to_rerun(workflow, previous) == {"a", "d"}
