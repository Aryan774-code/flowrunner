"""Run parameters: their names, and how they reach steps through the environment."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import Project
from flowrunner.cli import main, parse_params
from flowrunner.errors import FlowrunnerError, WorkflowError
from flowrunner.loader import parse_workflow
from flowrunner.models import param_name_problems


@pytest.mark.parametrize("name", ["a=b", "", "my-param", "1st", "with space", "a.b", "nul\0"])
def test_names_that_cannot_be_environment_variables_are_rejected_by_validate(name: str) -> None:
    with pytest.raises(WorkflowError, match="is not valid"):
        parse_workflow({"params": {name: 1}, "tasks": {"a": {"shell": "echo"}}})


def test_names_that_collide_as_environment_variables_are_rejected_by_validate() -> None:
    with pytest.raises(WorkflowError) as info:
        parse_workflow({"params": {"Date": 1, "date": 2, "rows": 3}, "tasks": {"a": {"shell": "echo"}}})
    assert info.value.problems == [
        "params: parameter names 'Date' and 'date' collide: both are exported as FLOWRUNNER_PARAM_DATE"
    ]


def test_ordinary_names_pass() -> None:
    assert param_name_problems(["rows", "_private", "output_dir", "Region2"]) == []


@pytest.mark.parametrize("pair", ["a-b=1", "1a=1", "a b=1", "a.b=1"])
def test_param_option_rejects_bad_names(pair: str) -> None:
    with pytest.raises(FlowrunnerError, match="is not valid"):
        parse_params([pair])


def test_param_option_rejects_names_that_collide() -> None:
    with pytest.raises(FlowrunnerError, match="'Date' and 'date' collide"):
        parse_params(["Date=1", "date=2"])
    assert parse_params(["date=1", "date=2"]) == {"date": 2}  # the same name twice: the last one counts


def test_a_param_option_may_not_collide_with_a_workflow_parameter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = tmp_path / "w.yml"
    workflow.write_text("params: {date: today}\ntasks:\n  a: {shell: [python, --version]}\n", encoding="utf-8")
    state = str(tmp_path / "state")

    assert main(["run", str(workflow), "--state-dir", state, "-p", "Date=tomorrow"]) == 2
    assert "'date' and 'Date' collide" in capsys.readouterr().err
    assert main(["status", "--state-dir", state, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []  # nothing was started


def test_lists_and_null_are_exported_as_json(project: Project) -> None:
    summary = project.run(
        """
        params: {tags: [north, 2, true], nothing: null, flag: true, rows: 5, ratio: 0.5, name: plain text,
                 nested: {a: [1]}}
        tasks:
          tags: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_TAGS}}
          nothing: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_NOTHING}}
          flag: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_FLAG}}
          rows: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_ROWS}}
          ratio: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_RATIO}}
          name: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_NAME}}
          nested: {python: "steps:read_env", args: {name: FLOWRUNNER_PARAM_NESTED}}
        """
    )
    assert summary.ok
    outputs = {task_id: record.output for task_id, record in project.tasks(summary.run_id).items()}
    assert json.loads(outputs["tags"]) == ["north", 2, True]
    assert outputs["nothing"] == "null"
    assert outputs["flag"] == "true"
    assert outputs["rows"] == "5"
    assert outputs["ratio"] == "0.5"
    assert outputs["name"] == "plain text"  # strings are not quoted
    assert json.loads(outputs["nested"]) == {"a": [1]}
