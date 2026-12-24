"""Every call of the product with the functions it calls or hands over, and what follows: reach, and ways in.

What a function returns is its caller's. A forwarder only hands a call on: its body is one ``return`` of one call. It is
a step of its caller, no door: a way into it is a way into what it calls, and its own call is none. It stays a door of
its own where a decorator registers it, and where no way leads into it. A function defined in another is given out where
a ``return`` or ``yield`` of the outer one names it: by its own name or any other, as one of the values a choice gives,
or in a container the source writes out: the values of a list, a tuple, a set or a dict, a comprehension, or containers
joined by an operator. A way into the outer one is then a way into it. What a call in the ``return`` gives back is not
followed, except an entry read off a container written out (``get``, ``pop``, ``items``, ``values``), which is the
container's. A dict's keys and what a lambda gives are not read.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from _whole_repo_checks.dotted_names import enclosing_names, last_name
from _whole_repo_checks.offline_app import import_shipped_modules, in_new_process, offline_app
from _whole_repo_checks.registered import is_registered
from _whole_repo_checks.settlement import Settled, Settlement
from _whole_repo_checks.source_calls import (
    FunctionNode,
    SourceCall,
    SourceFunction,
    product_calls,
    product_modules,
    product_packages,
    source_functions,
)


@dataclass(frozen=True)
class Way:
    """``call`` leads to a function, which its expression ``node`` calls or hands over for another to call."""

    call: SourceCall
    node: ast.expr

    @property
    def is_call(self) -> bool:
        """Whether ``call`` calls the function itself."""
        return self.node is self.call.node.func


def _forwarded(function: ast.AST) -> ast.Call | None:
    """The one call ``function`` returns, past its docstring and its imports, where it does nothing else."""
    if not isinstance(function, FunctionNode):
        return None
    statements = [node for node in function.body if not isinstance(node, ast.Import | ast.ImportFrom)]
    if ast.get_docstring(function, clean=False) is not None:
        statements = statements[1:]
    match statements:
        case [ast.Return(value=ast.Call() as call) | ast.Return(value=ast.Await(value=ast.Call() as call))]:
            return call
        case _:
            return None


def is_forwarder(function: ast.AST) -> bool:
    """Whether ``function`` only hands a call on, and no decorator registers it."""
    return _forwarded(function) is not None and not is_registered(function)


class CallGraph:
    """``functions`` of the product, by name with whether each is a method, and what each way of ``settled`` leads to.

    ``given_out`` holds, for a function, those it returns or yields.
    A function reaches the settled functions it calls. One it hands over may run later or never, and a method known by
    its name alone may be of any class. A way into a function is each of these, since a false one is seen and a missing
    one is not. A registry that runs a function stands in no function, so it is no :class:`Way`: :meth:`is_registered`
    tells it.
    """

    def __init__(
        self,
        functions: Iterable[SourceFunction],
        settled: Iterable[tuple[Way, Settled]],
        given_out: Mapping[str, Collection[str]],
    ) -> None:
        self.functions: dict[str, bool] = {}
        self._definitions: dict[str, list[FunctionNode]] = {}
        for function in functions:
            self.functions[function.name] = function.is_method
            self._definitions.setdefault(function.name, []).append(function.node)
        self._given_out = given_out
        self._settled: dict[int, frozenset[str]] = {}
        self._to_function: dict[str, list[Way]] = {}
        self._to_method: dict[str, list[Way]] = {}
        self._calls: list[tuple[str, Settled]] = []
        self._called: dict[str, set[str]] = {}
        for way, stands_for in settled:
            self._settled[id(way.node)] = stands_for.functions
            for name in stands_for.functions:
                self._to_function.setdefault(name, []).append(way)
            for method in stands_for.methods:
                self._to_method.setdefault(method, []).append(way)
            for name in enclosing_names(way.call.door) if way.is_call and stands_for.functions else ():
                if name in self.functions:
                    self._calls.append((name, stands_for))
                    self._called.setdefault(name, set()).update(stands_for.functions)

    def settled(self, node: ast.expr) -> frozenset[str]:
        """The functions ``node``, which a call of the product calls or hands over, surely leads to."""
        return self._settled.get(id(node), frozenset())

    def is_registered(self, function: str) -> bool:
        """Whether a decorator registers ``function``, so that it runs with no call of the product leading to it."""
        return any(is_registered(node) for node in self._definitions.get(function, ()))

    def ways_naming(self, function: str) -> list[Way]:
        """Every way that names ``function``, a method by its name alone too."""
        by_name = self._to_method.get(last_name(function), []) if self.functions.get(function) else []
        return self._to_function.get(function, []) + by_name

    def is_handed_on(self, call: SourceCall) -> bool:
        """Whether ``call`` is that of a forwarder some way leads into, and so a step of each of these ways."""
        function = call.around[-1]
        return is_forwarder(function) and _forwarded(function) is call.node and bool(self.ways_naming(call.door))

    def ways_into(self, function: str) -> list[Way]:
        """Every way that names ``function``, with those into each forwarder of it and into what gives it out."""
        ways: list[Way] = []
        pending, seen = [function], set[str]()
        while pending:
            if (current := pending.pop()) in seen:
                continue
            seen.add(current)
            for way in self.ways_naming(current):
                if way.is_call and self.is_handed_on(way.call):
                    pending.append(way.call.door)
                else:
                    ways.append(way)
            around = current.rpartition(".")[0]
            if current in self._given_out.get(around, ()):
                pending.append(around)
        return ways

    def reached_from(self, starts: Iterable[str]) -> frozenset[str]:
        """Each of ``starts`` that is a function, and all its calls reach, with those of the functions defined in it."""
        reached: set[str] = set()
        pending = [start for start in starts if start in self.functions or start in self._to_function]
        while pending:
            if (function := pending.pop()) not in reached:
                reached.add(function)
                pending += self._called.get(function, ())
        return frozenset(reached)

    def always_reaching(self, goals: Iterable[str]) -> frozenset[str]:
        """The ``goals``, and every function with a call that leads to one whatever it stands for."""
        reaching = set(goals)
        sure = [call for call in self._calls if call[1].is_complete and not call[1].methods]
        while added := {
            function for function, stands_for in sure if function not in reaching and stands_for.functions <= reaching
        }:
            reaching |= added
        return frozenset(reaching)

    def outermost(self, name: str) -> str | None:
        """The function ``name`` is, or stands in: the outermost where one is defined in another, ``None`` for none."""
        return next((outer for outer in reversed([*enclosing_names(name)]) if outer in self.functions), None)


def _ways(root: Path) -> list[Way]:
    return [Way(call, node) for call in product_calls(root) for node in call.used]


def _settle_product(root: Path) -> tuple[list[Settled], dict[str, set[str]]]:
    """What each way of the product stands for, and the functions each of its functions gives out."""
    with offline_app():
        import_shipped_modules(product_packages(root))
    modules = product_modules(root)
    functions = list(source_functions(modules))
    settlement = Settlement(modules, {function.name for function in functions})
    given_out: dict[str, set[str]] = {}
    for function in functions:
        given_out.setdefault(function.name, set()).update(settlement.given_out(function))
    return [settlement.of(way.call, way.node) for way in _ways(root)], given_out


@functools.cache
def call_graph(root: Path) -> CallGraph:
    """The call graph of the product of the tree at ``root``, made once in a process."""
    functions = source_functions(product_modules(root))
    settled, given_out = in_new_process(_settle_product, root)
    return CallGraph(functions, zip(_ways(root), settled, strict=True), given_out)
