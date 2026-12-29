"""``${{ ... }}`` placeholders: syntax, validation when loading, values when running."""

from __future__ import annotations

import sys

import pytest

from conftest import Project
from flowrunner.errors import WorkflowError
from flowrunner.loader import parse_workflow
from flowrunner.models import Status
from flowrunner.templates import TemplateError, check, has_placeholder, render

NAMESPACE = {
    "params": {"region": "north", "rows": 200, "archive": True, "tags": ["a", "b"], "nothing": None},
    "tasks": {
        "fetch": {"status": "success", "attempts": 1, "output": {"port": 8123, "items": [{"name": "anvil"}]}},
        "my-task": {"status": "success", "attempts": 1, "output": "plain text"},
        "skipped": {"status": "skipped", "attempts": 0, "output": None},
    },
}


@pytest.mark.parametrize(("text", "expected"), [
    ("no placeholder", "no placeholder"),
    ("${{ params.region }}", "north"),
    ("${{params.region}}", "north"),
    ("--rows=${{ params.rows }}", "--rows=200"),
    ("${{ params.archive }}", "true"),
    ("${{ params.tags }}", '["a", "b"]'),
    ("${{ params.tags[1] }}", "b"),
    ("${{ params.tags[-1] }}", "b"),
    ("http://127.0.0.1:${{ tasks.fetch.output.port }}/x", "http://127.0.0.1:8123/x"),
    ("${{ tasks.fetch.output.items[0].name }}", "anvil"),
    ('${{ tasks["my-task"].output }}', "plain text"),
    ("${{ tasks.fetch.status }}/${{ tasks.fetch.attempts }}", "success/1"),
    ("${{ tasks.fetch.output }}", '{"port": 8123, "items": [{"name": "anvil"}]}'),
    ("$${{ params.region }}", "${{ params.region }}"),
    ("a $${{ x }} b ${{ params.rows }}", "a ${{ x }} b 200"),
    ("$HOME ${HOME} {{ jinja }} $(( 1 + 1 ))", "$HOME ${HOME} {{ jinja }} $(( 1 + 1 ))"),
])
def test_render(text: str, expected: str) -> None:
    check(text)
    assert render(text, NAMESPACE) == expected


@pytest.mark.parametrize("text", [
    "${{ params.missing }}",
    "${{ params.nothing }}",
    "${{ tasks.fetch.output.items[5] }}",
    "${{ tasks.skipped.output }}",
    "${{ tasks.unknown.output.x }}",
    "${{ tasks.fetch.output.port.deeper }}",
])
def test_a_placeholder_without_a_value_is_an_error_not_an_empty_string(text: str) -> None:
    check(text)
    with pytest.raises(TemplateError, match="cannot fill in"):
        render(text, NAMESPACE)


@pytest.mark.parametrize("text", [
    "${{ }}",
    "${{ params }}",
    "${{ tasks }}",
    "${{ env.HOME }}",
    "${{ rows }}",
    "${{ params.rows > 1 }}",
    "${{ params.a and params.b }}",
    "${{ not params.a }}",
    "${{ 'text' }}",
    "${{ params.a.__class__() }}",
    "${{ params[params.key] }}",
    "${{ params[true] }}",
    "${{ tasks.my-task.output }}",
    "${{ params.rows",
    "${{ params.rows }} and ${{ open",
])
def test_anything_but_a_plain_reference_is_refused(text: str) -> None:
    with pytest.raises(TemplateError):
        check(text)


def test_check_names_the_tasks_that_are_read() -> None:
    text = "${{ tasks.a.output.x }} ${{ tasks['b-c'].status }} ${{ params.p }} $${{ tasks.d.output }}"
    assert check(text) == {"a", "b-c"}
    assert has_placeholder("x ${{ params.p }}") and not has_placeholder("x $${{ params.p }}")
    assert not has_placeholder("plain")


def problems(tasks: dict) -> list[str]:
    with pytest.raises(WorkflowError) as caught:
        parse_workflow({"tasks": tasks})
    return caught.value.problems


def test_the_loader_checks_placeholders_wherever_they_are_filled_in() -> None:
    found = problems({
        "a": {"shell": ["echo", "${{ params.x > 1 }}"]},
        "b": {"shell": "echo ${{ env.HOME }}"},
        "c": {"shell": "true", "env": {"X": "${{ nope }}"}},
        "d": {"shell": "true", "cwd": "${{ params.dir"},
        "e": {"shell": "true", "produces": ["${{ 1 }}"]},
        "f": {"shell": "true", "background": True, "ready": {"file": "${{ tasks }}"}},
    })
    assert len(found) == 6
    for task_id, where in zip("abcdef", ["shell", "shell", "env: X", "cwd", "produces", "ready: file"]):
        assert any(problem.startswith(f"task '{task_id}': {where}: ") for problem in found), (task_id, found)


def test_a_placeholder_may_only_read_tasks_that_are_upstream() -> None:
    found = problems({
        "first": {"shell": "true"},
        "second": {"shell": ["echo", "${{ tasks.first.output.x }}", "${{ tasks.ghost.output }}"]},
        "third": {"needs": "first", "shell": "true", "env": {"X": "${{ tasks.second.output }}"}},
    })
    assert found == [
        "task 'second': 'shell' refers to task 'first', which is not upstream of 'second' (add it to 'needs')",
        "task 'second': 'shell' refers to task 'ghost', which is not defined",
        "task 'third': 'env: X' refers to task 'second', which is not upstream of 'third' (add it to 'needs')",
    ]
    workflow = parse_workflow({"tasks": {
        "first": {"shell": "true"},
        "middle": {"needs": "first", "shell": "true"},
        "last": {"needs": "middle", "shell": ["echo", "${{ tasks.first.output }}"]},  # indirect is fine
    }})
    assert workflow.tasks["last"].shell == ("echo", "${{ tasks.first.output }}")


SHOW = "import json, os, sys; print(json.dumps({'argv': sys.argv[1:], 'env': os.environ.get('SHOWN'), 'cwd': os.getcwd()}))"


def test_values_reach_arguments_environment_and_working_directory(project: Project) -> None:
    (project.root / "sub dir").mkdir()
    summary = project.run(
        """
        tasks:
          show:
            shell: ["${{ params.py }}", "-c", "${{ params.code }}", "${{ params.words }}", "n=${{ params.n }}", "$${{ kept }}"]
            env: {SHOWN: "${{ params.dir }}/${{ params.n }}"}
            cwd: "${{ params.dir }}"
            capture: json
        """,
        {"py": sys.executable, "code": SHOW, "n": 3, "dir": "sub dir", "words": "two words; $(echo no) & more"},
    )
    assert summary.ok
    output = project.tasks(summary.run_id)["show"].output
    # An argument list is passed as it is: nothing in a value is run by a shell.
    assert output["argv"] == ["two words; $(echo no) & more", "n=3", "${{ kept }}"]
    assert output["env"] == "sub dir/3"
    assert output["cwd"].replace("\\", "/").endswith("/sub dir")


def test_a_placeholder_without_a_value_fails_the_task_before_anything_runs(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          first:
            shell: ["${{ params.py }}", "-c", "print('{}')"]
            capture: json
          second:
            needs: first
            shell: ["${{ params.py }}", "-c", "open('ran', 'w').close()", "${{ tasks.first.output.port }}"]
          third:
            needs: second
            shell: ["${{ params.py }}", "-c", "pass"]
        """,
        {"py": sys.executable},
    )
    tasks = project.tasks(summary.run_id)
    assert summary.tasks == {"first": Status.SUCCESS, "second": Status.FAILED, "third": Status.UPSTREAM_FAILED}
    assert tasks["second"].error == "cannot fill in ${{ tasks.first.output.port }}: it has no value"
    assert tasks["second"].attempts == 0 and not (project.root / "ran").exists()
    failed = [event for event in project.events(summary.run_id) if event["event"] == "task_failed"]
    assert [event["task"] for event in failed] == ["second"]


def test_a_task_that_is_skipped_by_when_does_not_need_its_values(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          only_sometimes:
            when: params.enabled
            shell: ["${{ params.py }}", "-c", "pass", "${{ params.not_given }}"]
        """,
        {"py": sys.executable, "enabled": False},
    )
    assert summary.tasks == {"only_sometimes": Status.SKIPPED}


def test_a_value_changed_on_resume_is_used(project: Project) -> None:
    workflow = project.load(
        """
        tasks:
          show:
            shell: ["${{ params.py }}", "-c", "import sys; print(sys.argv[1]); sys.exit(sys.argv[1] != 'right')", "${{ params.word }}"]
            capture: text
        """
    )
    engine = project.engine()
    first = engine.run(workflow, {"py": sys.executable, "word": "wrong"})
    assert not first.ok and project.tasks(first.run_id)["show"].output is None
    second = engine.resume(first.run_id, params={"word": "right"})
    assert second.ok and project.tasks(first.run_id)["show"].output == "right"
