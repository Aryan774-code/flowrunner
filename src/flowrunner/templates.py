"""Fill run-time values into a task definition: ``${{ tasks.fetch.output.port }}``.

A placeholder is ``${{ REFERENCE }}``, where the reference is a lookup that
starts at ``params`` or ``tasks``, in the syntax of ``when`` conditions::

    ${{ params.region }}
    ${{ tasks.fetch.output.items[0].name }}
    ${{ tasks["my-task"].output.port }}

There are no operators and no function calls. A string is inserted as it is,
any other value as JSON (``true``, ``5``, ``["a", "b"]``). A reference without
a value (a missing key, a task that was skipped) is an error rather than an
empty string, so a command never runs with a hole in it. ``$${{`` stands for a
literal ``${{``.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping
from typing import Any

from flowrunner.conditions import Condition, _evaluate
from flowrunner.errors import ConditionError, FlowrunnerError

#: The names a placeholder may start with (``env`` is not one: it is filled in itself).
TEMPLATE_ROOTS = frozenset({"params", "tasks"})
_PLACEHOLDER = re.compile(r"(\$?)\$\{\{(.*?)\}\}", re.DOTALL)
_OPENING = "${{"


class TemplateError(FlowrunnerError):
    """A ``${{ ... }}`` placeholder is malformed or has no value."""


def has_placeholder(text: str) -> bool:
    """Tell whether ``text`` contains at least one placeholder to fill in."""
    return any(not match.group(1) for match in _PLACEHOLDER.finditer(text))


def without_placeholders(text: str) -> str:
    """Return ``text`` with an ``x`` in the place of every placeholder to fill in."""
    return _PLACEHOLDER.sub(lambda match: match.group(0) if match.group(1) else "x", text)


def _reference(source: str) -> Condition:
    """Parse the inside of a placeholder and make sure it is a plain lookup."""
    text = source.strip()
    try:
        condition = Condition(text)
    except ConditionError as exc:
        raise TemplateError(f"invalid placeholder ${{{{ {text} }}}}: {exc}") from exc
    node: ast.AST = condition._tree.body
    while True:
        if isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Subscript):
            index = node.slice
            if isinstance(index, ast.UnaryOp) and isinstance(index.op, ast.USub):
                index = index.operand
            if not isinstance(index, ast.Constant) or isinstance(index.value, bool) or not isinstance(
                index.value, (str, int)
            ):
                raise TemplateError(
                    f"invalid placeholder ${{{{ {text} }}}}: an index must be a quoted key or a whole number"
                )
            node = node.value
        else:
            break
    if not isinstance(node, ast.Name) or node.id not in TEMPLATE_ROOTS or node is condition._tree.body:
        raise TemplateError(
            f"invalid placeholder ${{{{ {text} }}}}: expected a reference such as"
            " params.name or tasks.ID.output.field"
        )
    return condition


def check(text: str) -> set[str]:
    """Validate every placeholder in ``text`` and return the task ids they read.

    Raises :class:`TemplateError` for a placeholder that is not a plain
    reference, and for a ``${{`` that is never closed.
    """
    referenced: set[str] = set()
    for match in _PLACEHOLDER.finditer(text):
        if not match.group(1):
            referenced |= _reference(match.group(2)).referenced_tasks()
    if _OPENING in _PLACEHOLDER.sub("", text):
        raise TemplateError(f"'${{{{' without a closing '}}}}' in {text[:80]!r} (write '$${{{{' for a literal '${{{{')")
    return referenced


def render(text: str, namespace: Mapping[str, Any]) -> str:
    """Return ``text`` with every placeholder replaced by its value."""

    def replace(match: re.Match[str]) -> str:
        if match.group(1):  # "$${{ ... }}": one dollar less, nothing filled in
            return match.group(0)[1:]
        source = match.group(2).strip()
        condition = _reference(source)
        try:
            value = _evaluate(condition._tree.body, namespace)
        except ConditionError as exc:
            raise TemplateError(f"cannot fill in ${{{{ {source} }}}}: {exc}") from exc
        if value is None:
            raise TemplateError(f"cannot fill in ${{{{ {source} }}}}: it has no value")
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    return _PLACEHOLDER.sub(replace, text)
