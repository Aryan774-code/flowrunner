"""Tests for the dependency-graph helpers."""

from __future__ import annotations

import pytest

from flowrunner.dag import execution_levels, find_cycle, topological_order, upstream_of
from flowrunner.errors import WorkflowError

DIAMOND = {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}


def test_no_cycle_in_a_diamond() -> None:
    assert find_cycle(DIAMOND) is None


def test_finds_a_two_node_cycle() -> None:
    assert find_cycle({"a": ["b"], "b": ["a"]}) == ["a", "b", "a"]


def test_finds_a_cycle_behind_an_acyclic_prefix() -> None:
    graph = {"start": [], "a": ["start", "c"], "b": ["a"], "c": ["b"]}
    cycle = find_cycle(graph)
    assert cycle is not None
    assert cycle[0] == cycle[-1]
    assert set(cycle) == {"a", "b", "c"}


def test_self_dependency_is_a_cycle() -> None:
    assert find_cycle({"a": ["a"]}) == ["a", "a"]


def test_deep_chain_does_not_hit_the_recursion_limit() -> None:
    graph = {"n0": []} | {f"n{i}": [f"n{i - 1}"] for i in range(1, 5000)}
    assert find_cycle(graph) is None
    assert topological_order(graph)[-1] == "n4999"


def test_topological_order_respects_dependencies() -> None:
    order = topological_order(DIAMOND)
    assert order.index("a") < order.index("b") < order.index("d")
    assert order.index("c") < order.index("d")


def test_topological_order_is_stable_for_independent_nodes() -> None:
    assert topological_order({"z": [], "m": [], "a": []}) == ["z", "m", "a"]


def test_topological_order_rejects_cycles() -> None:
    with pytest.raises(WorkflowError, match="dependency cycle"):
        topological_order({"a": ["b"], "b": ["a"]})


def test_execution_levels_group_parallel_tasks() -> None:
    assert execution_levels(DIAMOND) == [["a"], ["b", "c"], ["d"]]


def test_execution_levels_use_the_deepest_dependency() -> None:
    graph = {"a": [], "b": ["a"], "c": ["a", "b"]}
    assert execution_levels(graph) == [["a"], ["b"], ["c"]]


def test_upstream_is_transitive() -> None:
    assert upstream_of(DIAMOND, "d") == {"a", "b", "c"}
    assert upstream_of(DIAMOND, "a") == set()
