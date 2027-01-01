"""Whether every way into a function of the product runs a guard: in the function itself, or in one that leads to it."""

from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

from _whole_repo_checks.call_graph import CallGraph, call_graph
from _whole_repo_checks.dotted_names import enclosing_names


def _is_guarded(graph: CallGraph, door: str, guarding: Collection[str]) -> bool:
    if graph.outermost(door) is None:
        return any(graph.functions.get(name) and name.rpartition(".")[0] == door for name in guarding)
    pending = [door]
    guarded = False
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        registered = next((outer for outer in enclosing_names(name) if graph.is_registered(outer)), None)
        if registered is not None and registered not in guarding:
            return False
        function = graph.outermost(name)
        if function is None:
            return False
        if function in seen:
            continue
        seen.add(function)
        if function in guarding:
            guarded = True
            continue
        ways = graph.ways_into(function)
        if not ways:
            return False
        pending += [way.call.door for way in ways]
    # Functions that only call each other lead from nowhere, so no guard stands before them.
    return guarded


def unguarded_doors(root: Path, doors: Collection[str], guards: Collection[str]) -> frozenset[str]:
    """The ``doors`` that some way leads into with none of ``guards`` on it.

    A door is the dotted name of a function of the product, or of a class, which stands for the methods it defines.
    A function is guarded where one of its calls always reaches a guard, or where it is called and every function that
    calls it is guarded. One a registry runs is guarded only by itself. Whether the guard runs before the door is not
    judged.
    """
    graph = call_graph(root)
    unknown = [guard for guard in guards if guard not in graph.functions]
    if unknown:
        raise ValueError(f"no function of the product to guard a door: {unknown}")
    guarding = graph.always_reaching(guards)
    return frozenset(door for door in doors if not _is_guarded(graph, door, guarding))
