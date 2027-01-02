"""Tests for the safe ``when`` expression evaluator."""

from __future__ import annotations

import json

import pytest

from flowrunner.conditions import Condition
from flowrunner.errors import ConditionError

NAMESPACE = {
    "params": {"archive": True, "region": "north", "rows": 50},
    "env": {"STAGE": "prod"},
    "tasks": {
        "clean": {"status": "success", "output": {"kept": 12, "tags": ["a", "b"]}, "attempts": 1},
        "probe": {"status": "skipped", "output": None, "attempts": 0},
    },
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("params.archive", True),
        ("not params.archive", False),
        ("params.region == 'north'", True),
        ("params.region != 'north'", False),
        ("params.rows > 10 and params.rows <= 50", True),
        ("10 < params.rows < 20", False),
        ("env.STAGE in ['prod', 'staging']", True),
        ("env['STAGE'] == 'prod'", True),
        ("tasks.clean.output.kept > 0", True),
        ("tasks.clean.status == 'success' and tasks.probe.status == 'skipped'", True),
        ("tasks.clean.output.tags[0] == 'a'", True),
        ("'b' in tasks.clean.output.tags", True),
        ("params.missing", False),
        ("params.missing is none", True),
        ("tasks.probe.output.anything", False),
        ("env.UNSET or params.archive", True),
        ("true and not false", True),
        ("params.rows > -1", True),
    ],
)
def test_evaluation(expression: str, expected: bool) -> None:
    assert Condition(expression).evaluate(NAMESPACE) is expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("params.region is 'north'", True),
        ("params.region is not 'north'", False),
        ("params.region is 'south'", False),
        ("tasks.clean.status is 'success'", True),
        ("params.rows is 5000", True),
        ("params.rows is 5000.0", True),
        ("params.rows is '5000'", False),
        ("params.tags is ['a', 'b']", True),
        # null, true and false are only themselves.
        ("params.one is true", False),
        ("params.one is not true", True),
        ("params.archive is true", True),
        ("params.zero is false", False),
        ("params.nothing is null", True),
        ("params.region is not null", True),
    ],
)
def test_is_compares_values_and_types_not_objects(expression: str, expected: bool) -> None:
    # Read from JSON, as in a run: none of these strings is the same object as the one in the expression.
    namespace = json.loads("""{
        "params": {"region": "north", "rows": 5000, "tags": ["a", "b"], "archive": true, "nothing": null,
                   "one": 1, "zero": 0},
        "tasks": {"clean": {"status": "success"}}
    }""")
    assert Condition(expression).evaluate(namespace) is expected


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('echo hi')",
        "params.rows + 1 > 2",
        "open('x')",
        "(lambda: 1)()",
        "[x for x in params]",
        "os.environ",
        "params.archive if true else false",
        "",
        "params.rows >",
    ],
)
def test_rejects_anything_outside_the_whitelist(expression: str) -> None:
    with pytest.raises(ConditionError):
        Condition(expression)


def test_dunder_attributes_are_plain_lookups_not_python_attributes() -> None:
    # "Attribute access" is a dictionary lookup, so this cannot reach type internals.
    assert Condition("params.__class__").evaluate(NAMESPACE) is False


def test_type_errors_are_reported_as_condition_errors() -> None:
    with pytest.raises(ConditionError, match="could not evaluate"):
        Condition("tasks.probe.output > 3").evaluate(NAMESPACE)


def test_referenced_tasks() -> None:
    condition = Condition("tasks.clean.output.kept > 0 and tasks['probe'].status == 'skipped'")
    assert condition.referenced_tasks() == {"clean", "probe"}


def test_unparsable_sources_are_condition_errors() -> None:
    for source in ("params.a\0", "-" * 100_000 + "1"):
        with pytest.raises(ConditionError):
            Condition(source)


def test_a_hyphenated_task_id_gets_a_hint_instead_of_a_syntax_complaint() -> None:
    with pytest.raises(ConditionError) as info:
        Condition("tasks.my-task.status == 'success'")
    message = str(info.value)
    assert 'tasks["my-task"]' in message
    assert "BinOp" not in message and "unknown name" not in message

    with pytest.raises(ConditionError, match=r'tasks\.load\.output\["row-count"\]'):
        Condition("tasks.load.output.row-count > 0")
    with pytest.raises(ConditionError, match="there is no arithmetic"):
        Condition("params.rows - 1 > 2")


def test_the_suggested_spelling_works() -> None:
    namespace = {"tasks": {"my-task": {"status": "success", "output": {"row-count": 3}}}}
    condition = Condition('tasks["my-task"].status == "success" and tasks["my-task"].output["row-count"] > 2')
    assert condition.referenced_tasks() == {"my-task"}
    assert condition.evaluate(namespace) is True
