"""Tests for workflow parsing and validation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from flowrunner.errors import WorkflowError
from flowrunner.loader import load_workflow, parse_workflow
from flowrunner.models import RetryPolicy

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


@pytest.mark.parametrize("name", ["etl_pipeline.yml", "retry_and_resume.yml", "cleanup_and_notify.yml"])
def test_bundled_examples_are_valid(name: str) -> None:
    workflow = load_workflow(EXAMPLES / name)
    assert workflow.tasks


def load_problems(tmp_path: Path, content: str | bytes) -> list[str]:
    path = tmp_path / "workflow.yml"
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    with pytest.raises(WorkflowError) as excinfo:
        load_workflow(path)
    return excinfo.value.problems


def test_duplicate_keys_are_rejected(tmp_path: Path) -> None:
    assert load_problems(tmp_path, "tasks:\n  a: {shell: one}\n  b: {shell: two}\n  a: {shell: three}\n") == [
        "duplicate key 'a' on line 4"
    ]
    # Reported together with the other problems.
    assert load_problems(tmp_path, "tasks:\n  a: {shell: one, shell: two, retrys: 1}\n") == [
        "duplicate key 'shell' on line 2", "task 'a': unknown key 'retrys'",
    ]


def test_merge_keys_may_be_overridden(tmp_path: Path) -> None:
    path = tmp_path / "workflow.yml"
    path.write_text(
        "tasks:\n"
        "  a: &base {shell: one, retries: 1, timeout: 5}\n"
        "  b: &more {<<: *base, retries: 2}\n"
        "  c: {<<: *more, retries: 3, shell: two}\n",
        encoding="utf-8",
    )
    tasks = load_workflow(path).tasks
    assert [(task.shell, task.retry.retries, task.timeout) for task in tasks.values()] == [
        ("one", 1, 5.0), ("one", 2, 5.0), ("two", 3, 5.0),
    ]


def test_unreadable_content_is_a_workflow_error(tmp_path: Path) -> None:
    assert "not valid UTF-8" in load_problems(tmp_path, b"# caf\xe9\ntasks: {a: {shell: x}}\n")[0]
    assert "month must be in 1..12" in load_problems(tmp_path, "params: {d: 2026-13-45}\ntasks: {a: {shell: x}}\n")[0]


@pytest.mark.parametrize("task_id", ["../evil", "a/b", "a\\b", "..", "a.b", "a\n", "", "C:a"])
def test_task_ids_cannot_escape_the_log_directory(task_id: str) -> None:
    with pytest.raises(WorkflowError, match="id must start with"):
        parse_workflow({"tasks": {task_id: {"shell": "x"}}})


def test_impossible_environment_names_and_numbers_are_rejected() -> None:
    found = problems("tasks: {a: {shell: x, env: {'A=B': 1, '': 2}, retry_delay: 1" + "0" * 400 + "}}")
    assert found == [
        "task 'a': 'retry_delay' must be a number >= 0",
        "task 'a': env: 'A=B' is not a valid environment variable name",
        "task 'a': env: '' is not a valid environment variable name",
    ]


def test_schedule_that_never_fires_is_rejected() -> None:
    assert any("never matches" in problem for problem in problems("schedule: {cron: '0 0 31 2 *'}\ntasks: {a: {shell: x}}"))


def test_retry_delay_overflow_is_capped() -> None:
    assert RetryPolicy(retries=5000, max_delay=5.0).delay_before(5000) == 5.0
    assert RetryPolicy(retries=5000, delay=0.0).delay_before(5000) == 0.0


@pytest.mark.parametrize("key", ["retry_delay", "retry_backoff", "retry_max_delay", "timeout", "grace_period"])
@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan"])
def test_numbers_must_be_finite(tmp_path: Path, key: str, value: str) -> None:
    path = tmp_path / "w.yml"
    path.write_text(f"tasks:\n  a:\n    shell: echo\n    {key}: {value}\n", encoding="utf-8")
    with pytest.raises(WorkflowError, match=f"'{key}' must be a number"):
        load_workflow(path)


@pytest.mark.parametrize("schedule", ['{cron: "*/61 * * * *"}', '{cron: "0 */24 * * *"}', '{every: "1_0"}',
                                      '{every: "1e3"}', "{every: .inf}", "{every: .nan}"])
def test_out_of_range_schedules_are_rejected(tmp_path: Path, schedule: str) -> None:
    path = tmp_path / "w.yml"
    path.write_text(f"schedule: {schedule}\ntasks:\n  a: {{shell: echo}}\n", encoding="utf-8")
    with pytest.raises(WorkflowError, match="schedule: "):
        load_workflow(path)


def test_grace_period_is_read_from_the_workflow() -> None:
    tasks = parse_workflow({"tasks": {"a": {"shell": "echo", "grace_period": 0}, "b": {"shell": "echo"}}}).tasks
    assert tasks["a"].grace_period == 0.0
    assert tasks["b"].grace_period is None
    with pytest.raises(WorkflowError, match="'grace_period' must be a number >= 0"):
        parse_workflow({"tasks": {"a": {"shell": "echo", "grace_period": -1}}})


@pytest.mark.skipif(os.name != "nt", reason="only cmd.exe stops at the first line")
def test_a_shell_string_with_several_lines_is_refused_on_windows() -> None:
    found = problems("tasks:\n  a:\n    shell: |\n      echo one\n\n      echo two\n  b: {shell: echo b}\n")
    assert len(found) == 1
    assert found[0].startswith("task 'a': 'shell' has more than one line, and cmd.exe on Windows runs only the first")
    for way_out in ("'&&'", "'shell: >'", "separate tasks", "as a list"):
        assert way_out in found[0]


@pytest.mark.parametrize("shell", ["|\n      echo one\n", ">\n      echo one &&\n      echo two\n",
                                   '"\\n\\n  echo one\\n\\n"', '"echo ${{\\n params.x\\n}}"'])
def test_a_shell_string_with_one_line_is_valid_however_it_is_written(shell: str) -> None:
    assert parse(f"tasks:\n  a:\n    shell: {shell}\n").tasks["a"].kind == "shell"


@pytest.mark.skipif(os.name == "nt", reason="refused on Windows")
def test_a_shell_string_with_several_lines_is_valid_elsewhere() -> None:
    assert parse("tasks:\n  a:\n    shell: |\n      echo one\n      echo two\n").tasks["a"].kind == "shell"
