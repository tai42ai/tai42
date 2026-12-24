"""Which expressions of the source stand for a class of a library, or for an instance of one.

A name such as ``run`` or ``get`` says nothing by itself: a method counts only on a receiver the source binds to the
class that has it. A receiver is bound by a call that makes the class, by an assignment from one, by an annotation
that names the class, or by a function whose return annotation does. A variable is told in its own scope. An attribute
or a function is told by its last name alone: once one is bound to the class, each of that name counts, whatever it is
an attribute of.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from types import UnionType

from _whole_repo_checks.dotted_names import absolute_name, last_name
from _whole_repo_checks.source_calls import FunctionNode, SourceCall, SourceModule

# The calls that take a class and make no instance of it.
_READS_A_CLASS = {"cast", "isinstance", "issubclass"}
# The methods that hand out an entry of a mapping of instances.
READS_AN_ENTRY = {"get", "items", "pop", "values"}


@dataclass(frozen=True)
class SourceClasses:
    """``names``, classes the source imports from ``libraries``, and ``own``, the shipped classes counted with them."""

    names: frozenset[str]
    libraries: frozenset[str]
    own: frozenset[str]

    def named_by(self, module: SourceModule, node: ast.expr) -> bool:
        """Whether ``node`` names one of the classes."""
        dotted = module.dotted(node)
        if last_name(dotted) in self.names and dotted.partition(".")[0] in self.libraries:
            return True
        return last_name(dotted) in self.own and not module.reads_a_library(node)

    def annotated_by(self, module: SourceModule, annotation: ast.expr | None) -> bool:
        """Whether ``annotation``, quoted or not, names one of the classes anywhere in it."""
        for node in ast.walk(annotation) if annotation is not None else ():
            if isinstance(node, ast.Name | ast.Attribute) and self.named_by(module, node):
                return True
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                try:
                    quoted = ast.parse(node.value, mode="eval").body
                except SyntaxError:
                    # A text inside a ``Literal`` or an ``Annotated`` need not be an expression.
                    continue
                if self.annotated_by(module, quoted):
                    return True
        return False

    def made_by(self, call: SourceCall) -> bool:
        """Whether ``call`` makes an instance of one, or hands the class over for another to make one."""
        function = call.node.func
        return (
            self.named_by(call.module, function)
            or (isinstance(function, ast.Attribute) and self.named_by(call.module, function.value))
            or (call.name not in _READS_A_CLASS and any(self.named_by(call.module, item) for item in call.node.args))
        )


def shipped_classes(modules: Iterable[SourceModule], *names: str) -> SourceClasses:
    """The classes ``names`` of ``modules``, with those that extend one."""
    return _with_extending(modules, SourceClasses(frozenset(), frozenset(), frozenset(names)))


def library_classes(
    modules: Iterable[SourceModule], names: Collection[str], libraries: Collection[str]
) -> SourceClasses:
    """The classes ``names`` of ``libraries``, with the classes of ``modules`` that extend one."""
    return _with_extending(modules, SourceClasses(frozenset(names), frozenset(libraries), frozenset()))


def _with_extending(modules: Iterable[SourceModule], classes: SourceClasses) -> SourceClasses:
    """``classes`` with every class of ``modules`` that extends one, and every other name one is assigned to."""
    named: list[tuple[SourceModule, str, list[ast.expr]]] = []
    for module in modules:
        for node in ast.walk(module.tree):
            if isinstance(node, ast.ClassDef):
                named.append((module, node.name, node.bases))
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name | ast.Attribute):
                value: list[ast.expr] = [node.value]
                named += [(module, last_name(module.dotted(target)), value) for target in node.targets]
    while (
        added := {
            name for module, name, sources in named if any(classes.named_by(module, source) for source in sources)
        }
        - classes.own
    ):
        classes = SourceClasses(classes.names, classes.libraries, classes.own | added)
    return classes


@dataclass(frozen=True)
class _Bindings:
    """What the statements of one scope bind each name to: the expressions it is taken from, and its annotations."""

    values: dict[str, list[ast.expr]] = field(default_factory=dict)
    annotations: dict[str, list[ast.expr]] = field(default_factory=dict)

    def bind(self, target: ast.AST | None, value: ast.expr) -> None:
        for node in ast.walk(target) if target is not None else ():
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                self.values.setdefault(node.id, []).append(value)

    def annotate(self, name: str, annotation: ast.expr | None) -> None:
        self.annotations.setdefault(name, []).extend([annotation] if annotation is not None else [])


def own_nodes(scope: ast.AST, ends: type | UnionType = FunctionNode | ast.ClassDef) -> Iterator[ast.AST]:
    """Every node of ``scope`` but what stands inside one of ``ends``: by default a function or a class of it."""
    pending = [*ast.iter_child_nodes(scope)][::-1]
    while pending:
        yield (node := pending.pop())
        if not isinstance(node, ends):
            pending += [*ast.iter_child_nodes(node)][::-1]


def bound_by(node: ast.AST) -> list[tuple[ast.AST | None, ast.expr]]:
    """Each target the statement or expression ``node`` binds, with what it is taken from."""
    match node:
        case ast.Assign(targets=targets, value=value):
            return [(target, value) for target in targets]
        case ast.AnnAssign(target=target, value=ast.expr() as value) | ast.NamedExpr(target=target, value=value):
            return [(target, value)]
        case ast.withitem(context_expr=value, optional_vars=target):
            return [(target, value)]
        case (
            ast.For(target=target, iter=value)
            | ast.AsyncFor(target=target, iter=value)
            | ast.comprehension(target=target, iter=value)
        ):
            return [(target, value)]
        case _:
            return []


def bindings(scope: ast.AST) -> _Bindings:
    bound = _Bindings()
    if isinstance(scope, FunctionNode):
        arguments = scope.args
        for item in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
            bound.annotate(item.arg, item.annotation)
    for node in own_nodes(scope):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bound.annotate(node.target.id, node.annotation)
        for target, value in bound_by(node):
            bound.bind(target, value)
    return bound


class Instances:
    """The expressions of ``modules`` that stand for an instance of ``classes``, or for a collection of them.

    ``given_by`` names what hands one out and has no annotation in ``modules``: a library's function or attribute.
    """

    def __init__(self, modules: Iterable[SourceModule], classes: SourceClasses, given_by: Collection[str] = ()) -> None:
        self._classes = classes
        self._modules = {module.name: module for module in modules}
        self._scopes: dict[ast.AST, _Bindings] = {}
        self._given_by = set(given_by)
        for module in self._modules.values():
            self._given_by.update(self._annotated(module))
        while added := {name for module in self._modules.values() for name in self._assigned(module)} - self._given_by:
            self._given_by |= added

    def _annotated(self, module: SourceModule) -> Iterator[str]:
        """The functions of ``module`` that return an instance, and the attributes annotated as one."""
        for node in ast.walk(module.tree):
            if isinstance(node, FunctionNode) and self._classes.annotated_by(module, node.returns):
                yield node.name
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.AnnAssign) and self._classes.annotated_by(module, item.annotation):
                        yield last_name(module.dotted(item.target))
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Attribute)
                and self._classes.annotated_by(module, node.annotation)
            ):
                yield node.target.attr

    def _assigned(self, module: SourceModule) -> Iterator[str]:
        """The attributes ``module`` assigns an instance to."""
        for around, node in _assignments(module.tree, (module.tree,)):
            attributes = [target.attr for target in node.targets if isinstance(target, ast.Attribute)]
            if attributes and self.holds(module, around, node.value):
                yield from attributes

    def called_on(self, call: SourceCall, names: Collection[str]) -> list[str]:
        """The methods of ``names`` that ``call`` calls, or hands over, on an instance."""
        return [method.attr for method in call.methods(names) if self.holds(call.module, call.around, method.value)]

    def holds(self, module: SourceModule, around: tuple[ast.AST, ...], node: ast.expr) -> bool:
        """Whether ``node``, standing in the functions ``around`` it, is an instance."""
        return self._holds(module, around, node, frozenset())

    def _holds(
        self, module: SourceModule, around: tuple[ast.AST, ...], node: ast.expr, seen: frozenset[tuple[ast.AST, str]]
    ) -> bool:
        match node:
            case ast.Await(value=inner) | ast.Subscript(value=inner) | ast.NamedExpr(value=inner):
                return self._holds(module, around, inner, seen)
            case ast.IfExp(body=first, orelse=second):
                return any(self._holds(module, around, item, seen) for item in (first, second))
            case ast.BoolOp(values=values):
                return any(self._holds(module, around, item, seen) for item in values)
            case ast.Attribute(attr=name):
                return name in self._given_by
            case ast.Call(func=function):
                if self._classes.named_by(module, function) or last_name(module.dotted(function)) in self._given_by:
                    return True
                if not isinstance(function, ast.Attribute):
                    return False
                return self._classes.named_by(module, function.value) or (
                    function.attr in READS_AN_ENTRY and self._holds(module, around, function.value, seen)
                )
            case ast.Name(id=name):
                return self._name_holds(module, around, name, seen)
            case _:
                return False

    def _name_holds(
        self, module: SourceModule, around: tuple[ast.AST, ...], name: str, seen: frozenset[tuple[ast.AST, str]]
    ) -> bool:
        for depth in range(len(around), 0, -1):
            scope = around[depth - 1]
            if scope not in self._scopes:
                self._scopes[scope] = bindings(scope)
            bound = self._scopes[scope]
            if name in bound.values or name in bound.annotations:
                if (scope, name) in seen:
                    return False
                seen |= {(scope, name)}
                return any(self._classes.annotated_by(module, item) for item in bound.annotations.get(name, [])) or any(
                    self._holds(module, around[:depth], item, seen) for item in bound.values.get(name, [])
                )
        bound_to = absolute_name(module.imported.get(name, ""), module.name, module.path)
        source, _, imported = bound_to.rpartition(".")
        if source not in self._modules or self._modules[source] is module:
            return False
        other = self._modules[source]
        return self._name_holds(other, (other.tree,), imported, seen)


def _assignments(node: ast.AST, around: tuple[ast.AST, ...]) -> Iterator[tuple[tuple[ast.AST, ...], ast.Assign]]:
    """Every assignment under ``node``, with the functions around it."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.Assign):
            yield around, child
        yield from _assignments(child, (*around, child) if isinstance(child, FunctionNode) else around)
