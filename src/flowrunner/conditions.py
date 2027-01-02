"""Safe evaluation of ``when`` expressions.

A condition is a small Python-like boolean expression such as::

    params.archive and tasks.clean.output.kept > 0

It is parsed with :mod:`ast` and interpreted by a whitelist-based walker.
Nothing is ever passed to ``eval``: there are no calls, no arithmetic, and
"attribute access" is only ever a dictionary lookup, so an expression cannot
reach Python internals.

Available names:

``params``  run parameters (workflow defaults merged with ``--param``)
``env``     the environment the task would run with
``tasks``   upstream tasks: ``tasks.<id>.status``, ``.output``, ``.attempts``

A lookup of a missing key yields ``None`` rather than an error, so
``tasks.a.output.rows`` is simply falsy when ``a`` produced no output.
"""

from __future__ import annotations

import ast
import operator
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from flowrunner.errors import ConditionError

ROOT_NAMES = frozenset({"params", "env", "tasks"})
# `tasks.my-task`, `params.dry-run`: a dotted name whose last part has hyphens in it.
_HYPHENATED = re.compile(r"\b((?:params|env|tasks)(?:\.\w+)*)\.(\w+(?:-\w+)+)")
_LITERAL_NAMES: dict[str, Any] = {"true": True, "false": False, "null": None, "none": None}


def _is(left: Any, right: Any) -> bool:
    """``is`` by value: two equal strings are not always one object, so Python's own ``is`` depends on chance."""
    if any(side is None or isinstance(side, bool) for side in (left, right)):
        return left is right
    numbers = (int, float)
    same_type = type(left) is type(right) or (isinstance(left, numbers) and isinstance(right, numbers))
    return same_type and bool(left == right)


_COMPARATORS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
    ast.Is: _is,
    ast.IsNot: lambda left, right: not _is(left, right),
}

_ALLOWED_NODES: tuple[type[ast.AST], ...] = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.Compare,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.Attribute,
    ast.Subscript,
    ast.List,
    ast.Tuple,
    *_COMPARATORS,
)


class Condition:
    """A parsed, validated ``when`` expression."""

    def __init__(self, source: str) -> None:
        self.source = source.strip()
        if not self.source:
            raise ConditionError("condition is empty")
        try:
            self._tree = ast.parse(self.source, mode="eval")
        except SyntaxError as exc:
            raise ConditionError(f"invalid syntax in condition {self.source!r}: {exc.msg}") from exc
        except (ValueError, MemoryError, RecursionError) as exc:  # a null byte, or absurdly deep nesting
            raise ConditionError(f"cannot parse condition {self.source[:80]!r}: {exc}") from exc
        self._validate()

    def _validate(self) -> None:
        for node in ast.walk(self._tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
                # `tasks.my-task.status` is read as a subtraction.
                match = _HYPHENATED.search(self.source)
                example = f'{match.group(1)}["{match.group(2)}"]' if match else 'tasks["my-task"]'
                raise ConditionError(
                    f"'-' is not supported in condition {self.source!r}: there is no arithmetic."
                    f" A task id or key that contains a hyphen has to be quoted: {example}"
                )
            if not isinstance(node, _ALLOWED_NODES):
                raise ConditionError(
                    f"unsupported syntax in condition {self.source!r}: {type(node).__name__}"
                )
            if isinstance(node, ast.Name):
                if node.id not in ROOT_NAMES and node.id.lower() not in _LITERAL_NAMES:
                    allowed = ", ".join(sorted(ROOT_NAMES))
                    raise ConditionError(
                        f"unknown name {node.id!r} in condition {self.source!r} (available: {allowed})"
                    )
            if isinstance(node, ast.Constant) and not isinstance(
                node.value, (str, int, float, bool, type(None))
            ):
                raise ConditionError(f"unsupported literal in condition {self.source!r}")

    def referenced_tasks(self) -> set[str]:
        """Return the task ids this condition reads through ``tasks.<id>``."""
        found: set[str] = set()
        for node in ast.walk(self._tree):
            if isinstance(node, ast.Attribute) and _is_name(node.value, "tasks"):
                found.add(node.attr)
            elif (
                isinstance(node, ast.Subscript)
                and _is_name(node.value, "tasks")
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                found.add(node.slice.value)
        return found

    def evaluate(self, namespace: Mapping[str, Any]) -> bool:
        """Evaluate the condition against ``namespace`` and return a boolean."""
        try:
            return bool(_evaluate(self._tree.body, namespace))
        except ConditionError:
            raise
        except Exception as exc:  # e.g. comparing None with a number
            raise ConditionError(
                f"could not evaluate condition {self.source!r}: {type(exc).__name__}: {exc}"
            ) from exc

    def __repr__(self) -> str:
        return f"Condition({self.source!r})"


def _is_name(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _lookup(container: Any, key: Any) -> Any:
    """Look ``key`` up in a mapping or sequence; missing entries give ``None``."""
    if container is None:
        return None
    if isinstance(container, Mapping):
        return container.get(key)
    if isinstance(container, Sequence) and not isinstance(container, str):
        if isinstance(key, int) and not isinstance(key, bool) and -len(container) <= key < len(container):
            return container[key]
        return None
    raise ConditionError(f"cannot look up {key!r} in a value of type {type(container).__name__}")


def _evaluate(node: ast.AST, namespace: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in ROOT_NAMES:
            return namespace.get(node.id, {})
        return _LITERAL_NAMES[node.id.lower()]
    if isinstance(node, ast.Attribute):
        return _lookup(_evaluate(node.value, namespace), node.attr)
    if isinstance(node, ast.Subscript):
        return _lookup(_evaluate(node.value, namespace), _evaluate(node.slice, namespace))
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_evaluate(element, namespace) for element in node.elts]
    if isinstance(node, ast.UnaryOp):
        operand = _evaluate(node.operand, namespace)
        return (not operand) if isinstance(node.op, ast.Not) else -operand
    if isinstance(node, ast.BoolOp):
        result: Any = isinstance(node.op, ast.And)
        for value_node in node.values:
            result = _evaluate(value_node, namespace)
            if isinstance(node.op, ast.And) and not result:
                return result
            if isinstance(node.op, ast.Or) and result:
                return result
        return result
    if isinstance(node, ast.Compare):
        left = _evaluate(node.left, namespace)
        for op, right_node in zip(node.ops, node.comparators):
            right = _evaluate(right_node, namespace)
            if not _COMPARATORS[type(op)](left, right):
                return False
            left = right
        return True
    raise ConditionError(f"unsupported syntax: {type(node).__name__}")  # pragma: no cover
