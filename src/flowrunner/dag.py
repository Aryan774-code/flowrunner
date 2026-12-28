"""Graph helpers for task dependency graphs.

A graph is a mapping ``node -> nodes it depends on``. Every function is pure
and deterministic: ties are broken by the insertion order of the mapping, so
the same workflow file always yields the same schedule.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from flowrunner.errors import WorkflowError

Graph = Mapping[str, Iterable[str]]


def find_cycle(graph: Graph) -> list[str] | None:
    """Return one dependency cycle as ``[a, b, ..., a]``, or ``None``.

    Uses an iterative three-colour depth-first search, so deep graphs cannot
    hit Python's recursion limit. Dependencies on unknown nodes are ignored
    here; the loader reports those separately.
    """
    white, grey, black = 0, 1, 2
    colour = {node: white for node in graph}

    for root in graph:
        if colour[root] != white:
            continue
        colour[root] = grey
        path = [root]
        stack = [iter(graph[root])]
        while stack:
            advanced = False
            for dep in stack[-1]:
                if dep not in colour:
                    continue
                if colour[dep] == grey:
                    return path[path.index(dep):] + [dep]
                if colour[dep] == white:
                    colour[dep] = grey
                    path.append(dep)
                    stack.append(iter(graph[dep]))
                    advanced = True
                    break
            if not advanced:
                colour[path.pop()] = black
                stack.pop()
    return None


def topological_order(graph: Graph) -> list[str]:
    """Return the nodes so that every node comes after its dependencies.

    Implements Kahn's algorithm. Raises :class:`WorkflowError` on a cycle.
    """
    remaining = {node: {dep for dep in deps if dep in graph} for node, deps in graph.items()}
    dependants: dict[str, list[str]] = {node: [] for node in graph}
    for node, deps in remaining.items():
        for dep in deps:
            dependants[dep].append(node)

    position = {node: index for index, node in enumerate(graph)}
    ready = [node for node, deps in remaining.items() if not deps]
    order: list[str] = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        released = []
        for dependant in dependants[node]:
            remaining[dependant].discard(node)
            if not remaining[dependant]:
                released.append(dependant)
        ready.extend(released)
        ready.sort(key=position.__getitem__)

    if len(order) != len(remaining):
        cycle = find_cycle(graph) or []
        raise WorkflowError(f"dependency cycle: {' -> '.join(cycle)}")
    return order


def execution_levels(graph: Graph) -> list[list[str]]:
    """Group nodes into levels; nodes in one level never depend on each other.

    Level 0 holds nodes without dependencies; every other node sits one level
    below its deepest dependency. This is what ``flowrunner validate`` prints
    to show which tasks can run in parallel.
    """
    depth: dict[str, int] = {}
    for node in topological_order(graph):
        deps = [dep for dep in graph[node] if dep in depth]
        depth[node] = 1 + max((depth[dep] for dep in deps), default=-1)
    levels: list[list[str]] = [[] for _ in range(max(depth.values(), default=-1) + 1)]
    for node, level in depth.items():
        levels[level].append(node)
    return levels


def upstream_of(graph: Graph, node: str) -> set[str]:
    """Return every node that ``node`` depends on, directly or transitively."""
    seen: set[str] = set()
    stack = [dep for dep in graph.get(node, ()) if dep in graph]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(dep for dep in graph[current] if dep in graph)
    return seen
