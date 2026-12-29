"""``capture`` (standard output becomes the task's output) and ``produces`` (expected files)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from conftest import Project
from flowrunner import executor
from flowrunner.errors import WorkflowError
from flowrunner.loader import parse_workflow
from flowrunner.models import Status

PY = {"py": sys.executable}


def run_one(project: Project, code: str, capture: str = "json", extra: str = "") -> tuple[str, object, str | None]:
    """Run one captured shell step; return its status, output and error."""
    (project.root / "step.py").write_text(code, encoding="utf-8")
    summary = project.run(
        f"""
        tasks:
          step:
            shell: ["${{{{ params.py }}}}", "step.py"]
            capture: {capture}
            {extra}
        """,
        PY,
    )
    record = project.tasks(summary.run_id)["step"]
    return record.status, record.output, record.error


def test_json_on_standard_output_becomes_the_output(project: Project) -> None:
    code = (
        "import json, sys\n"
        "print('progress goes to stderr', file=sys.stderr)\n"
        "print(json.dumps({'schema_version': 1, 'items': [1, 2], 'name': 'caf\\u00e9', 'none': None}))\n"
    )
    status, output, error = run_one(project, code)
    assert (status, error) == (Status.SUCCESS, None)
    assert output == {"schema_version": 1, "items": [1, 2], "name": "café", "none": None}


def test_text_output_is_kept_without_its_final_line_break(project: Project) -> None:
    status, output, _ = run_one(project, "print('  first line')\nprint('second line')\n", capture="text")
    assert status == Status.SUCCESS
    assert output == "  first line\nsecond line"  # also on Windows, where print() ends lines with "\r\n"


def test_utf8_output_with_a_byte_order_mark_is_read(project: Project) -> None:
    code = "import sys\nsys.stdout.buffer.write(b'\\xef\\xbb\\xbf{\"word\": \"na\\xc3\\xafve\"}\\r\\n')\n"
    assert run_one(project, code)[1] == {"word": "naïve"}


@pytest.mark.parametrize(("code", "message"), [
    ("print('not json')", "standard output is not valid JSON (capture: json): "),
    ("print('{\"a\": 1} trailing')", "standard output is not valid JSON (capture: json): "),
    ("print('{\"a\": NaN}')", "standard output is not valid JSON (capture: json): NaN is not valid JSON"),
    ("print('[Infinity]')", "standard output is not valid JSON (capture: json): Infinity is not valid JSON"),
    ("pass", "standard output is empty, expected JSON (capture: json)"),
    ("import sys; sys.stdout.buffer.write(b'\"\\xff\"')", "standard output is not valid UTF-8: "),
])
def test_output_that_is_not_json_fails_the_task(project: Project, code: str, message: str) -> None:
    status, output, error = run_one(project, code)
    assert status == Status.FAILED and output is None
    assert error is not None and error.startswith(message), error


def test_a_failing_step_has_no_output_and_keeps_its_own_error(project: Project) -> None:
    code = "import sys\nprint('{\"partial\": true}')\nprint('it broke', file=sys.stderr)\nsys.exit(3)\n"
    status, output, error = run_one(project, code)
    assert (status, output) == (Status.FAILED, None)
    # Standard output is copied to the log after standard error, so it is the last line there.
    assert error == 'exit code 3: {"partial": true}'


def test_output_above_the_limit_is_refused(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor, "CAPTURE_LIMIT_BYTES", 10)
    status, output, error = run_one(project, "print('[' + ', '.join(['1'] * 50) + ']')")
    assert status == Status.FAILED and output is None
    assert error is not None and error.startswith("captured standard output is too large: ")


def test_the_log_shows_both_streams_and_the_file_holds_only_standard_output(project: Project) -> None:
    (project.root / "step.py").write_text(
        "import sys\nprint('to stderr', file=sys.stderr)\nprint('{\"n\": 1}')\n", encoding="utf-8")
    summary = project.run('tasks: {step: {shell: ["${{ params.py }}", step.py], capture: json}}', PY)
    log = project.task_log(summary.run_id, "step").splitlines()
    assert log == ["--- attempt 1 ---", "to stderr", '{"n": 1}']
    captured = project.state_dir / "runs" / summary.run_id / "step.stdout"
    assert captured.read_bytes().strip() == b'{"n": 1}'


def test_each_attempt_starts_with_an_empty_capture(project: Project) -> None:
    code = (
        "import os, sys\n"
        "attempt = int(os.environ['FLOWRUNNER_ATTEMPT'])\n"
        "print('{\"attempt\": %d}' % attempt)\n"
        "sys.exit(attempt < 2)\n"
    )
    status, output, _ = run_one(project, code, extra="retries: 1\n            retry_delay: 0")
    assert (status, output) == (Status.SUCCESS, {"attempt": 2})


def test_a_field_of_the_output_is_passed_on_and_can_be_tested_in_when(project: Project) -> None:
    (project.root / "report.py").write_text(
        "import json\nprint(json.dumps({'count': 3, 'path': 'out/items file.txt', 'tags': ['a', 'b']}))\n",
        encoding="utf-8")
    (project.root / "show.py").write_text(
        "import json, os, sys\nprint(json.dumps({'argv': sys.argv[1:], 'tags': os.environ['TAGS']}))\n",
        encoding="utf-8")
    summary = project.run(
        """
        tasks:
          report:
            shell: ["${{ params.py }}", report.py]
            capture: json
          use:
            needs: report
            when: tasks.report.output.count > 0
            shell: ["${{ params.py }}", show.py, "${{ tasks.report.output.path }}", "--count=${{ tasks.report.output.count }}"]
            env: {TAGS: "${{ tasks.report.output.tags }}"}
            capture: json
          not_needed:
            needs: report
            when: tasks.report.output.count > 5
            shell: ["${{ params.py }}", show.py]
          python_step:
            needs: use
            python: steps:describe
        """,
        PY,
    )
    assert summary.tasks == {"report": Status.SUCCESS, "use": Status.SUCCESS, "not_needed": Status.SKIPPED,
                             "python_step": Status.SUCCESS}
    tasks = project.tasks(summary.run_id)
    assert tasks["use"].output == {"argv": ["out/items file.txt", "--count=3"], "tags": '["a", "b"]'}
    # A Python step sees captured output like the return value of another Python step.
    assert tasks["python_step"].output["outputs"]["report"]["count"] == 3


def test_captured_output_survives_a_resume(project: Project) -> None:
    (project.root / "count.py").write_text(
        "from pathlib import Path\n"
        "calls = Path('calls')\n"
        "calls.write_text(calls.read_text() + 'x' if calls.exists() else 'x')\n"
        "print('{\"value\": 7}')\n", encoding="utf-8")
    workflow = project.load(
        """
        tasks:
          first:
            shell: ["${{ params.py }}", count.py]
            capture: json
          second:
            needs: first
            shell: ["${{ params.py }}", "-c", "import sys, pathlib; sys.exit(not pathlib.Path('go').exists())", "${{ tasks.first.output.value }}"]
        """
    )
    engine = project.engine()
    first = engine.run(workflow, PY)
    assert first.tasks == {"first": Status.SUCCESS, "second": Status.FAILED}
    (project.root / "go").write_text("x", encoding="utf-8")
    assert engine.resume(first.run_id).ok
    assert (project.root / "calls").read_text() == "x"  # not run again
    assert project.tasks(first.run_id)["first"].output == {"value": 7}


# -- produces ------------------------------------------------------------------------


def test_a_step_that_leaves_its_files_behind_succeeds(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          write:
            shell: ["${{ params.py }}", "-c", "import pathlib; pathlib.Path('out').mkdir(); pathlib.Path('out/a.txt').write_text('a'); pathlib.Path('b.txt').write_text('')"]
            produces: [out/a.txt, b.txt]
          python_step:
            python: steps:count_call
            args: {path: calls.txt}
            produces: calls.txt
        """,
        PY,
    )
    assert summary.ok


def test_a_missing_file_fails_the_task_and_names_it(project: Project) -> None:
    summary = project.run(
        """
        tasks:
          write:
            shell: ["${{ params.py }}", "-c", "open('there.txt', 'w').close(); print('{}')"]
            capture: json
            produces: [there.txt, "${{ params.name }}.json", reports]
          python_step:
            python: steps:add
            args: {a: 1, b: 2}
            produces: sum.txt
          after:
            needs: write
            shell: ["${{ params.py }}", "-c", "pass"]
        """,
        {**PY, "name": "report"},
    )
    (project.root / "reports").mkdir()
    tasks = project.tasks(summary.run_id)
    assert summary.tasks == {"write": Status.FAILED, "python_step": Status.FAILED, "after": Status.UPSTREAM_FAILED}
    assert tasks["write"].error == "expected output file is missing: report.json, reports"
    assert (tasks["write"].exit_code, tasks["write"].output) == (0, None)
    assert tasks["python_step"].error == "expected output file is missing: sum.txt"
    assert tasks["python_step"].output is None


def test_a_directory_is_not_a_file_and_paths_follow_cwd(project: Project) -> None:
    (project.root / "work").mkdir()
    (project.root / "elsewhere.txt").write_text("x", encoding="utf-8")
    summary = project.run(
        """
        tasks:
          a_directory:
            shell: ["${{ params.py }}", "-c", "import os; os.mkdir('made')"]
            produces: made
          relative_to_cwd:
            cwd: work
            shell: ["${{ params.py }}", "-c", "open('inside.txt', 'w').close()"]
            produces: [inside.txt, ../elsewhere.txt]
          absolute:
            shell: ["${{ params.py }}", "-c", "pass"]
            produces: "${{ params.absolute }}"
        """,
        {**PY, "absolute": str(project.root / "elsewhere.txt")},
    )
    assert summary.tasks == {"a_directory": Status.FAILED, "relative_to_cwd": Status.SUCCESS,
                             "absolute": Status.SUCCESS}


def test_a_missing_file_is_retried_like_any_failure(project: Project) -> None:
    code = "import os; os.environ['FLOWRUNNER_ATTEMPT'] == '2' and open('late.txt', 'w').close()"
    summary = project.run(
        f"""
        tasks:
          write:
            shell: ["${{{{ params.py }}}}", "-c", "{code}"]
            produces: late.txt
            retries: 2
            retry_delay: 0
        """,
        PY,
    )
    assert summary.ok and project.tasks(summary.run_id)["write"].attempts == 2
    retries = [event for event in project.events(summary.run_id) if event["event"] == "task_retry"]
    assert [event["error"] for event in retries] == ["expected output file is missing: late.txt"]


# -- validation ------------------------------------------------------------------------


def problems(task: dict) -> list[str]:
    with pytest.raises(WorkflowError) as caught:
        parse_workflow({"tasks": {"t": task}})
    return caught.value.problems


def test_capture_and_produces_are_validated() -> None:
    assert problems({"shell": "true", "capture": "yaml"}) == ["task 't': 'capture' must be one of json, text"]
    assert problems({"shell": "true", "capture": True}) == ["task 't': 'capture' must be one of json, text"]
    assert problems({"python": "m:f", "capture": "json"}) == [
        "task 't': 'capture' is only valid for shell steps (a python step returns its output)"]
    for bad in (5, [1], [""], {"a": 1}):
        assert problems({"shell": "true", "produces": bad}) == [
            "task 't': 'produces' must be a file path or a list of file paths"]
    task = parse_workflow({"tasks": {"t": {"shell": "true", "produces": ["a", "b", "a"]}}}).tasks["t"]
    assert task.produces == ("a", "b") and task.capture is None
    assert parse_workflow({"tasks": {"t": {"shell": "true", "produces": "one"}}}).tasks["t"].produces == ("one",)


def test_read_capture_reports_a_file_that_cannot_be_read(tmp_path: Path) -> None:
    output, error = executor.read_capture(tmp_path / "missing.stdout", "json")
    assert output is None and error is not None and error.startswith("could not read captured standard output: ")
