"""Which calls lead to a function past the shared visit, whose ``start`` a door gives to it or to a request for one."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from _whole_repo_checks.call_graph import call_graph
from _whole_repo_checks.dotted_names import enclosing_names
from _whole_repo_checks.settlement import bound_to
from _whole_repo_checks.source_calls import SourceCall, product_calls

_VISIT = "tai42_skeleton.interactions.visit.visit"
# What takes the ``start`` of a visit: the visit itself, the app's property for it, and the request a door hands over.
_TAKES_A_START = (
    _VISIT,
    "tai42_skeleton.app.facets.interactions.InteractionsFacet.visit",
    "tai42_contract.interactions.visit.ToolHandOver.__init__",
)


@dataclass(frozen=True)
class OutsideWay:
    """``call`` leads to ``run`` with no visit on the way; it is ``run`` itself where no visit reaches its function."""

    call: SourceCall
    run: SourceCall

    @property
    def what(self) -> str:
        """What is wrong with ``call``."""
        if self.call is self.run:
            return "runs a tool outside the shared visit"
        return f"leads to the tool run at {self.run.place} outside the shared visit"


def _start_expressions(call: SourceCall) -> list[ast.expr]:
    """What ``call`` gives as ``start``, and what each name in it is bound to."""
    given = [keyword.value for keyword in call.node.keywords if keyword.arg == "start"]
    names = [node for value in given for node in ast.walk(value) if isinstance(node, ast.Name)]
    return given + [value for name in names for value in bound_to(call, name)]


def _starting_nodes(expression: ast.AST) -> Iterator[ast.AST]:
    """Every node of ``expression`` but what it awaits before the visit is called."""
    if isinstance(expression, ast.Lambda):
        yield from ast.walk(expression)
    elif not isinstance(expression, ast.Await):
        yield expression
        for child in ast.iter_child_nodes(expression):
            yield from _starting_nodes(child)


def calls_outside_a_visit(root: Path, judged: Iterable[SourceCall]) -> list[OutsideWay]:
    """Each call that leads to one of ``judged``, calls of the product, with no visit on the way, in source order.

    It is the judged call itself where no visit reaches its function. A function a visit reaches is inside only where
    every way into it is: in a start, or in a function that is inside; one a decorator registers never is, since the
    registry runs it with no visit. Each other way the graph knows is returned, once, with one of ``judged`` it leads
    to: a call of the function, a call it is handed to, and a call of a method by its name where only a run knows the
    receiver. A function that only hands a call on is no way, nor is one that returns a function defined in it: their
    callers are. The graph knows no way through a parameter, an attribute an object is given, or what a call gives
    back that is no class: a function called so is not returned for it.
    """
    graph = call_graph(root)
    starting = [way.call for name in _TAKES_A_START for way in graph.ways_naming(name) if way.is_call]
    if not starting:
        raise ValueError(f"no call of {_VISIT} under {root}")
    in_a_start = [
        node
        for call in starting
        for expression in _start_expressions(call)
        for node in _starting_nodes(expression)
        if isinstance(node, ast.expr)
    ]
    started = {function for node in in_a_start for function in graph.settled(node)}
    reached = graph.reached_from({_VISIT, *started})
    inside = {id(node) for node in in_a_start}
    outside: dict[int, OutsideWay] = {}
    seen: set[int] = set()
    runs = {id(run.node): run for run in judged}
    pending: list[tuple[SourceCall, ast.expr, SourceCall]] = [(run, run.node, run) for run in runs.values()]
    while pending:
        call, node, leads_to = pending.pop()
        run = runs.get(id(call.node), leads_to)
        # A call in a start, or in the visit itself, is inside: none that leads to it goes past a visit.
        if id(node) in inside or id(call.node) in seen or call.door == _VISIT:
            continue
        seen.add(id(call.node))
        is_handed_on = node is call.node and graph.is_handed_on(call)
        is_reached = not graph.is_registered(call.door) and not reached.isdisjoint(enclosing_names(call.door))
        if is_handed_on or is_reached:
            pending += [(way.call, way.node, run) for way in graph.ways_into(call.door)]
        else:
            outside[id(call.node)] = OutsideWay(call, run)
    return [outside[id(call.node)] for call in product_calls(root) if id(call.node) in outside]
