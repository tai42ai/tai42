"""What an expression of the product's source stands for, settled through the product as it is imported.

A name is settled where it stands: by what the nearest lambda, comprehension or function around it binds it to, else by
what its module holds. A choice stands for each of its parts. A container the source writes out, as a literal, a
comprehension or containers joined by an operator, holds all its parts; a dict's keys are not read. One that is spread
into another or joined to it adds the parts it holds, not itself. A name a target unpacks stands for the part at its
depth in the target, a starred one for the rest of its level. What only a run knows is unsettled: a parameter, an
attribute an object is given, what a function returns with no class in its annotation, what a ``yield`` is sent. So are
a lambda, a comparison, a slice, and an operator that joins no containers.
A name bound from itself, by a part, an attribute, a loop, an unpacking or a call of it, stands for its other bindings
alone: what is taken out of it that way is not followed.
A method on an unsettled receiver may be that of any class of the product, so it stands, by its name alone, for each
one: a method of the same name that is never called there is a false match a reader sees, where a call left out would
be seen by no one. A function called through an unsettled name or attribute has no name to go by: that call leads to
no function.
"""

from __future__ import annotations

import ast
import builtins
import functools
import inspect
import sys
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass
from types import MethodType, ModuleType
from typing import Any

from _whole_repo_checks.dotted_names import absolute_name, imported_names
from _whole_repo_checks.instances import READS_AN_ENTRY, bound_by, own_nodes
from _whole_repo_checks.offline_app import is_stand_in
from _whole_repo_checks.shipped import FIRST_PARTY
from _whole_repo_checks.source_calls import FunctionNode, SourceFunction, SourceModule, SourcePlace


@dataclass(frozen=True)
class Settled:
    """What an expression stands for: ``functions`` of the product, and ``methods`` only a name tells, of any class.

    ``is_complete`` says whether these are all it may stand for: not where a part is known by a run alone and has no
    method name to go by, nor where one is not of the product.
    """

    functions: frozenset[str]
    methods: frozenset[str]
    is_complete: bool


@dataclass(frozen=True)
class _Function:
    """A function of the source, by its dotted name: one the imported module does not hold."""

    name: str


@dataclass(frozen=True)
class _Held:
    """An object the imported product holds."""

    value: Any


@dataclass(frozen=True)
class _Made:
    """An instance of a class, or of one that extends it."""

    cls: type


@dataclass(frozen=True)
class _Super:
    """What ``super()`` gives in a method of a class."""

    cls: type


@dataclass(frozen=True)
class _Entries:
    """A container the source writes out."""

    values: tuple[_Value, ...]


@dataclass(frozen=True)
class _Member:
    """An attribute of a library's object: no function of the product, though the product may stand under it."""


@dataclass(frozen=True)
class _Unsettled:
    """What only a run knows; ``method`` where it is read off a receiver that is unsettled itself."""

    method: str = ""


type _Value = _Function | _Held | _Made | _Super | _Entries | _Member | _Unsettled

_UNSETTLED = _Unsettled()


def _is_product(value: Any) -> bool:
    module = getattr(value, "__module__", None)
    return isinstance(module, str) and module.startswith(FIRST_PARTY)


def _dotted(value: Any) -> str:
    return f"{value.__module__}.{value.__qualname__}".replace(".<locals>", "")


def _unwrapped(value: Any) -> Any:
    """The function under a method or a decorator's wrapper, ``value`` itself where there is none."""
    if isinstance(value, staticmethod | classmethod | MethodType):
        value = value.__func__
    # Read from the object's own dictionary: a stand-in answers any attribute it is asked for.
    while "__wrapped__" in getattr(value, "__dict__", {}):
        value = value.__wrapped__
    return value


def function_name(value: Any) -> str | None:
    """The dotted name of the product's function ``value`` calls, ``None`` where it calls none.

    A function defined in another is named under it. A class calls its ``__init__``, the one it inherits from a class
    of the product or its own, written out or not.
    """
    made = value if isinstance(value, type) else None
    if made is not None:
        value = inspect.getattr_static(made, "__init__", None)
    value = _unwrapped(value)
    # A function made at run time, such as a dataclass's ``__init__``, has no source.
    if inspect.isfunction(value) and _is_product(value) and not value.__code__.co_filename.startswith("<"):
        return _dotted(value)
    return f"{_dotted(made)}.__init__" if made is not None and _is_product(made) else None


def _held(value: Any) -> _Value:
    """``value`` as it is held: nothing yet, and what stands in for the app, say nothing of what a run holds."""
    return _UNSETTLED if value is None or is_stand_in(value) else _Held(value)


def _object(dotted: str) -> Any:
    """What stands under the path ``dotted`` of an imported module and the classes in it, ``None`` for nothing."""
    parts = dotted.split(".")
    depth = next((depth for depth in range(len(parts), 0, -1) if ".".join(parts[:depth]) in sys.modules), 0)
    value: Any = sys.modules.get(".".join(parts[:depth]))
    for name in parts[depth:]:
        value = inspect.getattr_static(value, name, None)
    return value


def _is_filled_at_run_time(value: Any) -> bool:
    """Whether ``value``, read off a class, only says where an instance keeps the attribute, or how it is computed."""
    return function_name(value) is None and hasattr(type(value), "__get__")


def _extending(cls: type) -> Iterator[type]:
    """``cls`` and every class that extends it."""
    pending, seen = [cls], {cls}
    while pending:
        yield (current := pending.pop())
        extending = [one for one in type.__subclasses__(current) if one not in seen]
        seen.update(extending)
        pending += extending


def _contents(value: _Value) -> list[_Value] | None:
    """What the container ``value`` holds, ``None`` for what is no container."""
    match value:
        case _Entries(values):
            return list(values)
        case _Held(value=str() | bytes() | bytearray() | range()):
            return None
        case _Held(value=Mapping() as held) if not _is_product(type(held)):
            return [_held(item) for item in held.values()]
        case _Held(value=Sequence() | Set() as held) if not _is_product(type(held)):
            return [_held(item) for item in held]
        case _:
            return None


def _leaves(value: _Value) -> list[_Value]:
    """``value``, or for a container each thing in it and in those it holds, and what a run may have added."""
    leaves: list[_Value] = []
    pending, seen = [value], set[int]()
    while pending:
        current = pending.pop()
        contents = _contents(current)
        if contents is None:
            leaves.append(current)
        elif id(held := getattr(current, "value", current)) not in seen:
            seen.add(id(held))
            leaves.append(_UNSETTLED)
            pending += contents
    return leaves


def _taken_from(value: _Value) -> list[_Value]:
    """What a subscript, a loop or a ``with`` takes out of ``value``: one thing it holds, or one a run put in."""
    if (contents := _contents(value)) is not None:
        return [_UNSETTLED, *contents]
    # A class with a subscript is the class itself.
    return [value if isinstance(value, _Held) and isinstance(value.value, type) else _UNSETTLED]


def _read_by_method(container: _Value, method: str) -> list[_Value]:
    """What ``method``, one of ``READS_AN_ENTRY``, gives of ``container``: all its entries, or one of them.

    A pair of ``items`` holds the value alone: a dict's keys are not read.
    """
    match method:
        case "values":
            return [container]
        case "items":
            return [_Entries(tuple(_Entries((entry,)) for entry in _taken_from(container)))]
        case _:
            return _taken_from(container)


def _read_off_a_class(cls: type, name: str) -> Iterator[_Value]:
    """What ``name`` may be on the product's class ``cls``, on one that extends it, or on an instance of either."""
    # A class need not name the protocol it stands for.
    if getattr(cls, "_is_protocol", False) or inspect.getattr_static(cls, "__getattr__", None) is not None:
        yield _Unsettled(name)
    for one in _extending(cls):
        value = inspect.getattr_static(one, name, None)
        if function_name(value) is None:
            # An instance may hold its own.
            yield _UNSETTLED
        if not _is_filled_at_run_time(value):
            yield _held(value)


def _attribute(value: _Value, name: str) -> Iterator[_Value]:
    """What the attribute ``name`` of ``value`` stands for."""
    match value:
        case _Unsettled() | _Member() | _Function():
            yield _Unsettled(name)
        case _Held(value=type() as cls) | _Made(cls=cls) if _is_product(cls):
            yield from _read_off_a_class(cls, name)
        case _Super(cls):
            for one in _extending(cls):
                after = one.__mro__[one.__mro__.index(cls) + 1 :]
                yield _held(next((vars(base)[name] for base in after if name in vars(base)), None))
        case _Held(value=held) if _is_product(type(held)):
            read = inspect.getattr_static(held, name, None)
            if read is not None and not _is_filled_at_run_time(read):
                yield _held(read)
            elif inspect.getattr_static(type(held), "__getattr__", None) is not None:
                yield _Unsettled(name)
            else:
                yield _UNSETTLED
        case _:
            yield _Member()


def _made_by(called: _Value) -> _Value:
    """What a call of ``called`` gives: an instance of the class it is, or of the one its annotation names."""
    # The class of an object is no object of the class ``type``.
    if not isinstance(called, _Held) or called.value is type:
        return _UNSETTLED
    if isinstance(called.value, type):
        return _Made(called.value)
    function = _unwrapped(called.value)
    if not inspect.isfunction(function) or not _is_product(function):
        return _UNSETTLED
    annotation = function.__annotations__.get("return")
    if isinstance(annotation, str):
        annotation = function.__globals__.get(annotation)
    return _Made(annotation) if isinstance(annotation, type) and _is_product(annotation) else _UNSETTLED


def _written_out(node: ast.expr) -> list[tuple[ast.expr, bool]] | None:
    """The parts of the container ``node`` writes out, each with whether it is spread into it (``*`` or ``**``).

    ``None`` where it writes out none. A dict's keys are not among them: what is taken out of a dict is a value.
    """
    match node:
        case ast.Dict(keys=keys, values=values):
            return [(value, key is None) for key, value in zip(keys, values, strict=True)]
        case ast.List(elts=parts) | ast.Tuple(elts=parts) | ast.Set(elts=parts):
            return [(part.value, True) if isinstance(part, ast.Starred) else (part, False) for part in parts]
        case ast.ListComp(elt=part) | ast.SetComp(elt=part) | ast.GeneratorExp(elt=part) | ast.DictComp(value=part):
            return [(part, False)]
        case _:
            return None


def _spread(value: _Value) -> list[_Value]:
    """What ``value`` adds to a container it is spread into: all it holds, or itself where it is no container."""
    contents = _contents(value)
    return [value] if contents is None else contents


def _joined_container(sides: list[_Value]) -> _Value:
    """What an operator makes of ``sides``: a container of all they hold where one of them is a container."""
    if all(_contents(side) is None for side in sides):
        return _UNSETTLED
    return _Entries(tuple(entry for side in sides for entry in _spread(side)))


def _alternatives(node: ast.expr) -> list[ast.expr] | None:
    """The parts of ``node`` one of which is its value: none for a constant, ``None`` for what is not read by parts."""
    match node:
        case ast.Await(value=inner) | ast.NamedExpr(value=inner) | ast.Starred(value=inner):
            return [inner]
        case ast.IfExp(body=first, orelse=second):
            return [first, second]
        case ast.BoolOp(values=values):
            return values
        case ast.Constant() | ast.JoinedStr():
            return []
        case _:
            return None


_Comprehension = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
# What a function gives a value out by.
_Gives = ast.Return | ast.Yield | ast.YieldFrom
# What binds names, inside a function or a module, for what stands in it alone.
_InnerScope = ast.Lambda | _Comprehension


def _names_bound(target: ast.AST, steps: int) -> Iterator[tuple[str, int]]:
    """Each name ``target`` binds, with how many things are taken out, one of another, of what it is bound from.

    ``steps`` are those taken before ``target`` is bound. Each unpacking takes one more; a starred name holds a list of
    what its level has left, so it is one step short of the names beside it.
    """
    match target:
        case ast.Name(id=name):
            yield name, steps
        case ast.Tuple(elts=parts) | ast.List(elts=parts):
            for part in parts:
                yield from _names_bound(part, steps + 1)
        case ast.Starred(value=rest):
            yield from _names_bound(rest, steps - 1)


class _Scope:
    """What a function, a module, a lambda or a comprehension binds each name to in its own statements.

    ``values`` holds each expression a name is bound to, with how many things are taken out of it, one of another,
    to reach the name; ``given`` what a caller fills, and the classes the scope defines.
    """

    def __init__(self, scope: ast.AST) -> None:
        self.values: dict[str, list[tuple[ast.expr, int]]] = {}
        self.functions: set[str] = set()
        self.imports: dict[str, str] = {}
        self.given: set[str] = set()
        if isinstance(scope, FunctionNode | ast.Lambda):
            self.given |= {item.arg for item in ast.iter_child_nodes(scope.args) if isinstance(item, ast.arg)}
        own: Iterable[ast.AST]
        if isinstance(scope, _Comprehension):
            own = scope.generators
        else:
            # A walrus in a comprehension binds its name around it; the loops of the comprehension do not.
            ends = FunctionNode | ast.ClassDef | ast.Lambda
            own = (node for node in own_nodes(scope, ends) if not isinstance(node, ast.comprehension))
        for node in own:
            if isinstance(node, FunctionNode):
                self.functions.add(node.name)
            elif isinstance(node, ast.ClassDef):
                self.given.add(node.name)
            elif isinstance(node, ast.Import | ast.ImportFrom):
                self.imports |= imported_names(ast.Module([node], []))
            # An assignment binds the value whole; a loop or a ``with`` takes one thing out of it.
            taken_first = 0 if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) else 1
            for target, value in bound_by(node):
                for name, steps in _names_bound(target, taken_first) if target is not None else ():
                    self.values.setdefault(name, []).append((value, steps))

    def binds(self, name: str) -> bool:
        return name in self.values or name in self.functions or name in self.imports or name in self.given


@functools.cache
def _scope(node: ast.AST) -> _Scope:
    return _Scope(node)


def _standing_in(scope: _InnerScope) -> list[ast.AST]:
    """What stands in ``scope``: the defaults of a lambda, and what the first loop reads, stand around it."""
    if isinstance(scope, ast.Lambda):
        return [scope.body]
    results = [scope.key, scope.value] if isinstance(scope, ast.DictComp) else [scope.elt]
    first, *others = scope.generators
    return [*results, *first.ifs, *others]


@functools.cache
def _inner_scopes(module: ast.Module) -> dict[ast.AST, tuple[ast.AST, ...]]:
    """Each name of ``module`` in a lambda or a comprehension, with every one it stands in, the innermost first."""
    around: dict[ast.AST, tuple[ast.AST, ...]] = {}
    # The walk gives a node before what stands in it.
    for scope in ast.walk(module):
        for part in _standing_in(scope) if isinstance(scope, _InnerScope) else ():
            for name in ast.walk(part):
                if isinstance(name, ast.Name):
                    around[name] = (scope, *around.get(name, ()))
    return around


def _binding_scope(place: SourcePlace, depth: int, name: ast.Name) -> tuple[int, _Scope]:
    """The nearest scope that binds ``name``, standing at ``depth`` of those around ``place``, else the module's.

    It is given with the depth of the function it is or stands in, 0 for the module.
    """
    inner = [(depth, scope) for scope in _inner_scopes(place.module.tree).get(name, ())]
    around = [(level, place.around[level]) for level in range(depth, 0, -1)]
    scopes = ((level, _scope(node)) for level, node in [*inner, *around])
    return next((found for found in scopes if found[1].binds(name.id)), (0, _scope(place.module.tree)))


def bound_to(place: SourcePlace, name: ast.Name) -> list[ast.expr]:
    """The expressions the nearest scope that binds ``name``, which stands in ``place``, binds it to.

    None where it binds the name to a parameter, a function, a class or an import, or where no scope binds it.
    """
    _, scope = _binding_scope(place, len(place.around) - 1, name)
    return [value for value, _ in scope.values.get(name.id, ())]


def _reads_a_library(place: SourcePlace, depth: int, node: ast.Attribute) -> bool:
    """Whether the first name of the dotted ``node`` is a library's, imported where the name is bound."""
    root: ast.expr = node
    while isinstance(root, ast.Attribute):
        root = root.value
    if not isinstance(root, ast.Name) or not place.module.reads_a_library(node):
        return False
    _, scope = _binding_scope(place, depth, root)
    return root.id in scope.imports


class Settlement:
    """What the expressions of ``modules``, all imported, stand for; ``functions`` are all theirs."""

    def __init__(self, modules: Iterable[SourceModule], functions: Collection[str]) -> None:
        self._modules = {module.name: module for module in modules}
        self._functions = functions
        # What a decorator put in a function's place, where the wrapper does not say what it wraps.
        self._in_place_of = {
            id(value): function
            for function in functions
            if (value := _object(function)) is not None
            and not isinstance(value, ModuleType)
            and not is_stand_in(value)
            and function_name(value) != function
        }

    def of(self, place: SourcePlace, node: ast.expr) -> Settled:
        """What ``node``, which stands at ``place``, may stand for: of a container, all it holds (a dict's values)."""
        values = self._settle(place, len(place.around) - 1, node, frozenset())
        functions: set[str] = set()
        methods: set[str] = set()
        is_complete = True
        for leaf in (leaf for value in values for leaf in _leaves(value)):
            match leaf:
                case _Function(name):
                    functions.add(name)
                case _Held(value) if name := self._in_place_of.get(id(value)) or function_name(value):
                    functions.add(name)
                case _Unsettled(method) if method:
                    methods.add(method)
                case _:
                    is_complete = False
        return Settled(frozenset(functions), frozenset(methods), is_complete)

    def given_out(self, function: SourceFunction) -> frozenset[str]:
        """The functions that what ``function`` returns or yields may stand for.

        One it hands to a call there is not among them: that call leads to it by itself.
        """
        results = [node.value for node in own_nodes(function.node) if isinstance(node, _Gives)]
        return frozenset(name for value in results if value is not None for name in self.of(function, value).functions)

    def _settle(
        self, place: SourcePlace, depth: int, node: ast.expr, seen: frozenset[tuple[_Scope, str]]
    ) -> list[_Value]:
        """What ``node``, standing at ``depth`` of the functions around ``place``, stands for."""

        def settled(nodes: Iterable[ast.expr]) -> list[_Value]:
            return [value for item in nodes for value in self._settle(place, depth, item, seen)]

        match node:
            case ast.Name():
                return self._name(place, depth, node, seen)
            case ast.Attribute(value=receiver, attr=name):
                read = [value for held in settled([receiver]) for value in self._attribute(held, name)]
                return [_Member()] if _Unsettled(name) in read and _reads_a_library(place, depth, node) else read
            case ast.Subscript(value=container):
                return [value for held in settled([container]) for value in _taken_from(held)]
            case ast.Call(func=ast.Name(id="super"), args=[]):
                return [_Super(owner) if (owner := self._owner(place)) is not None else _UNSETTLED]
            case ast.Call(func=ast.Attribute(value=receiver, attr=name)) if name in READS_AN_ENTRY and (
                held := [value for value in settled([receiver]) if _contents(value) is not None]
            ):
                return [entry for value in held for entry in _read_by_method(value, name)]
            case ast.Call(func=function):
                # What makes a function is called where it stands: that call leads to it by itself.
                return [_made_by(value) for value in settled([function])]
            case ast.BinOp(left=left, right=right):
                return [_joined_container(settled([left, right]))]
            case _ if (parts := _written_out(node)) is not None:
                entries = [
                    entry
                    for part, is_spread in parts
                    for value in settled([part])
                    for entry in (_spread(value) if is_spread else [value])
                ]
                return [_Entries(tuple(entries))]
            case _:
                alternatives = _alternatives(node)
                return [_UNSETTLED] if alternatives is None else settled(alternatives)

    def _attribute(self, value: _Value, name: str) -> list[_Value]:
        if isinstance(value, _Held) and isinstance(value.value, ModuleType):
            return [self._in_module(value.value.__name__, name)]
        return [*_attribute(value, name)]

    def _name(
        self, place: SourcePlace, depth: int, node: ast.Name, seen: frozenset[tuple[_Scope, str]]
    ) -> list[_Value]:
        module, name = place.module, node.id
        level, scope = _binding_scope(place, depth, node)
        if scope is _scope(module.tree):
            held = self._in_module(module.name, name)
            return [_Held(getattr(builtins, name)) if held is _UNSETTLED and hasattr(builtins, name) else held]
        if (scope, name) in seen:
            return []
        values: list[_Value] = []
        for value, steps in scope.values.get(name, ()):
            bound = self._settle(place, level, value, seen | {(scope, name)})
            for _ in range(steps):
                bound = [part for item in bound for part in _taken_from(item)]
            values += bound
        if name in scope.functions:
            values.append(_Function(f"{module.name}.{place.function_around(level)}.{name}"))
        if name in scope.imports:
            source, _, imported = absolute_name(scope.imports[name], module.name, module.path).rpartition(".")
            values.append(self._in_module(source, imported))
        if name in scope.given:
            values.append(self._given(place, scope, name))
        return values

    def _in_module(self, module: str, name: str) -> _Value:
        """What ``name`` is in ``module``: what it holds, a module under it, or what its source says it gives."""
        dotted = f"{module}.{name}" if module else name
        held = _held(inspect.getattr_static(sys.modules.get(module), name, sys.modules.get(dotted)))
        if held is not _UNSETTLED or module not in self._modules:
            return held
        if dotted in self._functions:
            return _Function(dotted)
        # A module that gives a name only when it is asked for imports it for its types.
        source = self._modules[module]
        given = absolute_name(source.imported.get(name, ""), module, source.path)
        return self._in_module(*given.rpartition(".")[::2]) if given not in ("", dotted) else _UNSETTLED

    def _given(self, place: SourcePlace, scope: _Scope, name: str) -> _Value:
        """What a caller of ``scope`` fills ``name`` with: for a method's ``self`` or ``cls``, one of its class."""
        is_method = len(place.around) > 1 and scope is _scope(place.around[1])
        owner = self._owner(place) if is_method and name in ("self", "cls") else None
        return _UNSETTLED if owner is None else _Made(owner)

    @staticmethod
    def _owner(place: SourcePlace) -> type | None:
        """The class whose method ``place`` stands in, ``None`` where it stands in none."""
        owner = _object(f"{place.module.name}.{place.owner}") if place.owner else None
        return owner if isinstance(owner, type) else None
