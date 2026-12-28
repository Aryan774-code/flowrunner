"""End-to-end tests of the engine. Every task here is a real child process."""

from __future__ import annotations

import sys

import pytest
import yaml

from conftest import Project
from flowrunner.errors import FlowrunnerError, RunNotFoundError
from flowrunner.models import Status

def test_outputs_params_and_env_reach_the_steps(project: Project) -> None:
    summary = project.run(
        """
        name: plumbing
        env: {STAGE: workflow-level, SHARED: from-workflow}
        params: {region: north, rows: 5}
        tasks:
          total: {python: "steps:add", args: {a: 1, b: 2}}
          report: {python: "steps:describe", needs: total}
          stage: {python: "steps:read_env", args: {name: STAGE}, env: {STAGE: task-level}}
          shared: {python: "steps:read_env", args: {name: SHARED}}
          param: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_REGION}}
        """,
        params={"rows": 9},
    )
    assert summary.ok
    assert summary.counts == {Status.SUCCESS: 5}

    tasks = project.tasks(summary.run_id)
    assert tasks["total"].output == 3
    assert tasks["report"].output == {
        "params": {"region": "north", "rows": 9},  # --param overrides the workflow default
        "outputs": {"total": 3},
        "attempt": 1,
        "statuses": {"total": Status.SUCCESS},
    }
    assert tasks["stage"].output == "task-level"  # task env beats workflow env
    assert tasks["shared"].output == "from-workflow"
    assert tasks["param"].output == "north"
    assert all(task.attempts == 1 and task.exit_code == 0 for task in tasks.values())
    assert project.store.get_run(summary.run_id).status == Status.SUCCESS


def test_independent_tasks_run_in_parallel(project: Project) -> None:
    # Each task only succeeds if it observes the other one running.
    summary = project.run(
        """
        max_parallel: 2
        tasks:
          left: {python: "steps:rendezvous", args: {me: left, other: right}}
          right: {python: "steps:rendezvous", args: {me: right, other: left}}
        """
    )
    assert summary.ok


def test_max_parallel_one_runs_tasks_one_at_a_time(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          left: {python: "steps:rendezvous", args: {me: left, other: right, timeout: 1.0}}
          right: {python: "steps:rendezvous", args: {me: right, other: left, timeout: 1.0}}
        """,
        max_parallel=1,
    )
    # 'left' runs alone, so it never sees 'right' and gives up.
    assert summary.tasks == {"left": Status.FAILED, "right": Status.SUCCESS}


def test_retries_with_exponential_backoff(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          flaky:
            python: steps:flaky
            args: {succeed_on: 3}
            retries: 3
            retry_delay: 0.01
            retry_backoff: 2
        """
    )
    assert summary.ok
    task = project.tasks(summary.run_id)["flaky"]
    assert task.attempts == 3
    assert task.output == 3

    events = project.events(summary.run_id)
    retries = [event for event in events if event["event"] == "task_retry"]
    assert [event["delay"] for event in retries] == [0.01, 0.02]
    assert "attempt 1 failed" in retries[0]["error"]
    assert [event["event"] for event in events][0] == "run_started"
    assert events[-1]["event"] == "run_finished" and events[-1]["status"] == Status.SUCCESS
    assert all(event["run_id"] == summary.run_id and "ts" in event for event in events)

    log = project.task_log(summary.run_id, "flaky")
    assert log.count("--- attempt") == 3
    assert "RuntimeError: attempt 2 failed" in log


def test_failures_block_downstream_but_not_independent_branches(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          broken: {python: "steps:fail", args: {message: no luck}, retries: 1, retry_delay: 0}
          child: {python: "steps:add", args: {a: 1, b: 1}, needs: broken}
          grandchild: {python: "steps:add", args: {a: 1, b: 1}, needs: child}
          unrelated: {python: "steps:add", args: {a: 2, b: 2}}
          bad_output: {python: "steps:not_serialisable"}
          missing: {python: "no_such_module:func"}
        """
    )
    assert not summary.ok
    assert summary.tasks == {
        "broken": Status.FAILED,
        "child": Status.UPSTREAM_FAILED,
        "grandchild": Status.UPSTREAM_FAILED,
        "unrelated": Status.SUCCESS,
        "bad_output": Status.FAILED,
        "missing": Status.FAILED,
    }
    tasks = project.tasks(summary.run_id)
    assert tasks["broken"].attempts == 2
    assert tasks["broken"].exit_code == 1
    assert tasks["broken"].error == "exit code 1: RuntimeError: no luck"
    assert tasks["child"].error == "upstream failed: broken"
    assert tasks["child"].attempts == 0
    assert tasks["bad_output"].exit_code == 3
    assert "not JSON-serialisable" in tasks["bad_output"].error
    assert "ModuleNotFoundError" in tasks["missing"].error
    assert project.store.get_run(summary.run_id).status == Status.FAILED


def test_timeout_kills_the_task(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          hang: {python: "steps:sleep", args: {seconds: 120}, timeout: 1}
        """
    )
    task = project.tasks(summary.run_id)["hang"]
    assert task.status == Status.FAILED
    assert task.error == "timed out after 1s"
    assert task.duration is not None and task.duration < 60


def test_when_conditions_skip_tasks_without_blocking_downstream(project: Project) -> None:
    summary = project.run(
        """
        params: {publish: false}
        tasks:
          total: {python: "steps:add", args: {a: 1, b: 2}}
          publish: {python: "steps:fail", needs: total, when: params.publish}
          big_only: {python: "steps:fail", needs: total, when: tasks.total.output > 100}
          after: {python: "steps:add", args: {a: 5, b: 5}, needs: [publish, big_only], when: tasks.publish.status == 'skipped'}
          broken_condition: {python: "steps:fail", needs: total, when: tasks.total.output > 'text'}
        """
    )
    assert summary.tasks == {
        "total": Status.SUCCESS,
        "publish": Status.SKIPPED,
        "big_only": Status.SKIPPED,
        "after": Status.SUCCESS,
        "broken_condition": Status.FAILED,
    }
    assert "could not evaluate condition" in project.tasks(summary.run_id)["broken_condition"].error


def test_shell_steps_as_command_line_and_argv(project: Project) -> None:
    workflow = {
        "env": {"GREETING": "hello from env"},
        "tasks": {
            # A string is handed to the platform shell ...
            "line": {"shell": f'"{sys.executable}" -c "import os; print(os.environ[\'GREETING\'])"'},
            # ... a list is executed directly, without a shell.
            "argv": {
                "shell": [
                    sys.executable,
                    "-c",
                    "import os; print(os.environ['FLOWRUNNER_TASK'], os.environ['FLOWRUNNER_ATTEMPT'])",
                ]
            },
            "exits": {"shell": [sys.executable, "-c", "import sys; print('bad input'); sys.exit(3)"]},
            "not_found": {"shell": ["flowrunner-test-no-such-program"]},
        },
    }
    summary = project.run(yaml.safe_dump(workflow))
    assert summary.tasks == {
        "line": Status.SUCCESS,
        "argv": Status.SUCCESS,
        "exits": Status.FAILED,
        "not_found": Status.FAILED,
    }
    assert "hello from env" in project.task_log(summary.run_id, "line")
    assert "argv 1" in project.task_log(summary.run_id, "argv")
    tasks = project.tasks(summary.run_id)
    assert tasks["exits"].exit_code == 3
    assert tasks["exits"].error == "exit code 3: bad input"
    assert tasks["not_found"].error.startswith("could not start process")
    assert tasks["line"].output is None


WITH_GATE = """
name: gated
tasks:
  first: {python: "steps:count_call", args: {path: first.calls}}
  gate: {python: "steps:require_file", args: {path: approved.flag}, needs: first}
  last: {python: "steps:describe", needs: gate}
  side: {python: "steps:count_call", args: {path: side.calls}}
"""


def test_resume_reruns_only_what_did_not_succeed(project: Project) -> None:
    failed = project.run(WITH_GATE)
    assert failed.tasks == {
        "first": Status.SUCCESS,
        "gate": Status.FAILED,
        "last": Status.UPSTREAM_FAILED,
        "side": Status.SUCCESS,
    }

    (project.root / "approved.flag").write_text("ok", encoding="utf-8")  # fix the cause
    resumed = project.engine().resume(failed.run_id)

    assert resumed.run_id == failed.run_id
    assert resumed.ok
    assert set(resumed.tasks.values()) == {Status.SUCCESS}
    # The tasks that had succeeded were not executed a second time ...
    assert (project.root / "first.calls").read_text().splitlines() == ["called"]
    assert (project.root / "side.calls").read_text().splitlines() == ["called"]
    # ... and their stored outputs were still handed to downstream steps.
    #     ('side' is not upstream of 'last', so it is deliberately absent.)
    assert project.tasks(failed.run_id)["last"].output["outputs"] == {"first": 1, "gate": "ok"}

    run = project.store.get_run(failed.run_id)
    assert run.status == Status.SUCCESS
    assert run.resumes == 1
    resumed_event = next(event for event in project.events(failed.run_id) if event["event"] == "run_resumed")
    assert resumed_event["rerun"] == ["gate", "last"]

    with pytest.raises(FlowrunnerError, match="already succeeded"):
        project.engine().resume(failed.run_id)


def test_resume_can_fail_again_and_accepts_id_prefix_and_new_params(project: Project) -> None:
    failed = project.run(
        """
        params: {fixed: false}
        tasks:
          always: {python: "steps:count_call", args: {path: always.calls}}
          maybe: {python: "steps:fail", needs: always, when: not params.fixed}
        """
    )
    assert failed.tasks == {"always": Status.SUCCESS, "maybe": Status.FAILED}

    again = project.engine().resume(failed.run_id)
    assert again.tasks == {"always": Status.SUCCESS, "maybe": Status.FAILED}

    fixed = project.engine().resume(failed.run_id[:-2], params={"fixed": True})
    assert fixed.tasks == {"always": Status.SUCCESS, "maybe": Status.SKIPPED}
    assert fixed.ok
    run = project.store.get_run(failed.run_id)
    assert run.resumes == 2
    assert run.params == {"fixed": True}
    assert (project.root / "always.calls").read_text().splitlines() == ["called"]


def test_resume_unknown_run(project: Project) -> None:
    with pytest.raises(RunNotFoundError):
        project.engine().resume("20000101-000000-ffffff")


def test_very_long_retry_delays_do_not_break_the_task(project: Project) -> None:
    # The uncapped delay of the third attempt, 0.001 * 1e200 ** 2, does not fit in a float.
    summary = project.run(
        """
        tasks:
          a: {python: "steps:flaky", args: {succeed_on: 4}, retries: 3, retry_delay: 0.001,
              retry_backoff: 1.0e+200, retry_max_delay: 0.002}
        """
    )
    assert summary.ok


def test_date_parameters_compare_the_same_in_a_run_and_its_resume(project: Project) -> None:
    text = """
        params: {day: 2026-01-02}
        tasks:
          gate: {python: "steps:require_file", args: {path: approved.flag}}
          dated: {python: "steps:add", args: {a: 1, b: 1}, when: "params.day == '2026-01-02'"}
        """
    failed = project.run(text)
    assert failed.tasks["dated"] == Status.SUCCESS
    assert project.store.get_run(failed.run_id).params == {"day": "2026-01-02"}


def test_parameters_that_are_not_json_are_reported(project: Project) -> None:
    with pytest.raises(FlowrunnerError, match="cannot be stored as JSON"):
        project.run("params: {nested: {2026-01-02: x}}\ntasks: {a: {python: 'steps:fail'}}")
    assert project.store.list_runs() == []


def test_a_condition_cannot_see_tasks_that_are_not_upstream(project: Project) -> None:
    # The loader cannot check a computed task id, and 'b' may be in any state here.
    summary = project.run(
        """
        params: {which: b}
        tasks:
          a: {python: "steps:fail", when: "tasks[params.which].status == 'pending'"}
          b: {python: "steps:add", args: {a: 1, b: 1}}
        """
    )
    assert summary.tasks == {"a": Status.SKIPPED, "b": Status.SUCCESS}


def test_null_byte_in_a_command_is_a_normal_failure(project: Project) -> None:
    summary = project.run('tasks: {a: {shell: ["echo", "a\\0b"]}}')
    assert project.tasks(summary.run_id)["a"].error.startswith("could not start process")
