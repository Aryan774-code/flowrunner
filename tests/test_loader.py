"""Tests for workflow parsing and validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from flowrunner.errors import WorkflowError
from flowrunner.loader import load_workflow, parse_workflow

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def parse(text: str) -> Any:
    return parse_workflow(yaml.safe_load(text))


def problems(text: str) -> list[str]:
    with pytest.raises(WorkflowError) as excinfo:
        parse(text)
    return excinfo.value.problems


def test_parses_a_complete_workflow() -> None:
    workflow = parse(
        """
        name: demo
        env: {STAGE: test, DEBUG: true, WORKERS: 3}
        params: {rows: 10}
        max_parallel: 2
        schedule: {every: 5m}
        tasks:
          fetch:
            python: pkg.steps:fetch
            args: {limit: 5}
            retries: 2
            retry_delay: 0.5
            retry_backoff: 3
            retry_max_delay: 4
            timeout: 30
          build:
            needs: fetch
            shell: echo building
            env: {TARGET: release}
          publish:
            needs: [fetch, build, build]
            shell: [python, -c, "print('hi')"]
            when: params.rows > 0 and tasks.build.status == 'success'
        """
    )
    assert workflow.name == "demo"
    assert workflow.env == {"STAGE": "test", "DEBUG": "true", "WORKERS": "3"}
    assert workflow.max_parallel == 2
    assert list(workflow.tasks) == ["fetch", "build", "publish"]

    fetch = workflow.tasks["fetch"]
    assert fetch.kind == "python"
    assert fetch.args == {"limit": 5}
    assert fetch.timeout == 30.0
    assert fetch.retry.max_attempts == 3
    assert [fetch.retry.delay_before(attempt) for attempt in (1, 2, 3, 4)] == [0.0, 0.5, 1.5, 4.0]

    assert workflow.tasks["build"].needs == ("fetch",)
    assert workflow.tasks["build"].kind == "shell"
    assert workflow.tasks["publish"].needs == ("fetch", "build")
    assert workflow.tasks["publish"].shell == ("python", "-c", "print('hi')")


def test_detects_cycles() -> None:
    found = problems(
        """
        tasks:
          a: {shell: echo a, needs: c}
          b: {shell: echo b, needs: a}
          c: {shell: echo c, needs: b}
        """
    )
    assert len(found) == 1
    assert found[0].startswith("dependency cycle: ")
    assert found[0].count("->") == 3


def test_reports_unknown_and_self_dependencies() -> None:
    found = problems(
        """
        tasks:
          a: {shell: echo a, needs: [ghost]}
          b: {shell: echo b, needs: b}
        """
    )
    assert "task 'a': needs unknown task 'ghost'" in found
    assert "task 'b': a task cannot need itself" in found


def test_reports_every_problem_in_one_pass() -> None:
    found = problems(
        """
        nmae: typo
        max_parallel: 0
        tasks:
          both: {shell: echo a, python: "mod:func"}
          neither: {needs: both}
          bad-target: {python: not_a_target}
          typo: {shell: echo a, retrys: 3}
          negative: {shell: echo a, retries: -1, timeout: 0}
          1bad: {shell: echo a}
        """
    )
    text = "\n".join(found)
    assert "unknown top-level key 'nmae'" in text
    assert "'max_parallel' must be a positive integer" in text
    assert "task 'both': exactly one of 'shell' and 'python' is required" in text
    assert "task 'neither': exactly one of 'shell' and 'python' is required" in text
    assert "task 'bad-target': 'python' must look like" in text
    assert "task 'typo': unknown key 'retrys'" in text
    assert "task 'negative': 'retries' must be an integer >= 0" in text
    assert "task 'negative': 'timeout' must be a number > 0" in text
    assert "task '1bad': id must start with" in text


def test_when_must_be_valid_and_refer_to_upstream_tasks() -> None:
    found = problems(
        """
        tasks:
          a: {shell: echo a}
          b: {shell: echo b}
          c: {shell: echo c, needs: a, when: "tasks.b.status == 'success'"}
          d: {shell: echo d, when: "tasks.nope.status == 'success'"}
          e: {shell: echo e, when: "import os"}
        """
    )
    text = "\n".join(found)
    assert "task 'c': 'when' refers to task 'b', which is not upstream of 'c'" in text
    assert "task 'd': 'when' refers to task 'nope', which is not defined" in text
    assert "task 'e': invalid syntax in condition" in text


def test_when_may_use_transitive_upstream_tasks_and_yaml_booleans() -> None:
    workflow = parse(
        """
        tasks:
          a: {shell: echo a}
          b: {shell: echo b, needs: a}
          c: {shell: echo c, needs: b, when: "tasks.a.status == 'success'"}
          d: {shell: echo d, when: false}
        """
    )
    assert workflow.tasks["d"].when == "false"


@pytest.mark.parametrize(
    "schedule",
    ["{every: soon}", "{cron: '* * *'}", "{every: 5m, cron: '* * * * *'}", "{each: 5m}", "hourly"],
)
def test_invalid_schedules_are_rejected(schedule: str) -> None:
    found = problems(f"schedule: {schedule}\ntasks:\n  a: {{shell: echo a}}\n")
    assert any("schedule" in problem for problem in found)


@pytest.mark.parametrize("document", ["[]", "tasks: {}", "tasks: [a, b]", "just a string"])
def test_rejects_documents_without_tasks(document: str) -> None:
    with pytest.raises(WorkflowError):
        parse(document)


def test_load_workflow_reports_missing_files_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(WorkflowError, match="cannot read workflow file"):
        load_workflow(tmp_path / "missing.yml")
    broken = tmp_path / "broken.yml"
    broken.write_text("tasks: [unclosed", encoding="utf-8")
    with pytest.raises(WorkflowError, match="invalid YAML"):
        load_workflow(broken)


def test_load_workflow_records_path_hash_and_default_name(tmp_path: Path) -> None:
    path = tmp_path / "nightly.yml"
    path.write_text("tasks:\n  a: {shell: echo a}\n", encoding="utf-8")
    workflow = load_workflow(path)
    assert workflow.name == "nightly"
    assert workflow.path == path.resolve()
    assert workflow.base_dir == tmp_path.resolve()
    assert len(workflow.source_hash) == 64


@pytest.mark.parametrize("name", ["etl_pipeline.yml", "retry_and_resume.yml"])
def test_bundled_examples_are_valid(name: str) -> None:
    workflow = load_workflow(EXAMPLES / name)
    assert workflow.tasks
