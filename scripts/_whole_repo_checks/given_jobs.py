"""The functions a backend plugin's source gives its queue library to run, resolved in its imported modules."""

from __future__ import annotations

import ast
import inspect
import pkgutil
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, cast

from _whole_repo_checks.shipped import FIRST_PARTY
from _whole_repo_checks.source_calls import FunctionNode, SourceCall, SourceModule, source_calls

# The decorators that make a function a job.
_DECORATORS = {"task", "shared_task", "job"}
# The methods of a queue, a scheduler or an app that take a job, with the position they take it at.
_JOB_AT = {
    "create_job": 0,
    "cron": 1,
    "enqueue": 0,
    "enqueue_at": 1,
    "enqueue_call": 0,
    "enqueue_in": 1,
    "enqueue_job": 0,
    "register_task": 0,
    "schedule": 1,
    "send_task": 0,
    "task": 0,
    "task()": 0,
}
_JOB_KEYWORDS = {"func", "f", "function", "coroutine"}
# The lists of jobs a worker is told of, as an argument or as an attribute of its settings.
_JOB_LISTS = {"functions", "cron_jobs"}
# Any other method that by its name queues or schedules.
_QUEUES = re.compile("enqueue|schedule")


@dataclass(frozen=True)
class GivenJob:
    """The job ``source`` names in the function ``door``: ``function``, ``None`` where the source does not say."""

    function: Callable[..., Any] | None
    door: str
    source: str
    place: str


@dataclass(frozen=True)
class _Given:
    """An expression of ``module`` that gives a job, read in the function or module ``door``."""

    module: SourceModule
    door: str
    node: ast.expr


def _argument(call: ast.Call, position: int, keywords: set[str]) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return next((keyword.value for keyword in call.keywords if keyword.arg in keywords), None)


def _listed(module: SourceModule, door: str, value: ast.expr) -> Iterator[_Given]:
    """Each job of a list a worker is told of, taken out of the calls that wrap it."""
    for item in value.elts if isinstance(value, ast.List | ast.Tuple) else [value]:
        job = item
        while isinstance(job, ast.Call) and (wrapped := _argument(job, 0, _JOB_KEYWORDS)) is not None:
            job = wrapped
        yield _Given(module, door, job)


def _given_by_definitions(module: SourceModule) -> Iterator[_Given]:
    """The functions a decorator makes jobs, and the lists in the body of a class of worker settings."""
    for node in ast.walk(module.tree):
        if isinstance(node, FunctionNode):
            called = [item.func if isinstance(item, ast.Call) else item for item in node.decorator_list]
            if any(module.dotted(name).rpartition(".")[2] in _DECORATORS for name in called):
                yield _Given(module, module.name, ast.copy_location(ast.Name(node.name), node))
        elif isinstance(node, ast.ClassDef):
            for statement in node.body:
                if not isinstance(statement, ast.Assign | ast.AnnAssign) or statement.value is None:
                    continue
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                if any(isinstance(target, ast.Name) and target.id in _JOB_LISTS for target in targets):
                    yield from _listed(module, f"{module.name}.{node.name}", statement.value)


def _given_by_call(call: SourceCall, own_functions: set[str]) -> Iterator[_Given]:
    for keyword in call.node.keywords:
        if keyword.arg in _JOB_LISTS:
            yield from _listed(call.module, call.door, keyword.value)
    # A queue takes a job by a method. A function called by its name is a helper, and the plugin's own is read itself.
    if isinstance(call.node.func, ast.Name) and call.node.func.id in {*call.module.imported, *own_functions}:
        return
    if call.name in _JOB_AT:
        job = _argument(call.node, _JOB_AT[call.name], _JOB_KEYWORDS)
        # ``@app.task(name=…)`` makes a decorator and takes no job itself.
        if job is not None or call.name != "task":
            yield _Given(call.module, call.door, job or call.node)
    # A method of the plugin's own is read where it queues, and a call given nothing names no job.
    elif _QUEUES.search(call.name) and call.name not in own_functions and (call.node.args or call.node.keywords):
        yield _Given(call.module, call.door, call.node)


def _parameter_of(given: _Given) -> FunctionNode | None:
    """The innermost function around ``given`` that takes it as a parameter, ``None`` where none does."""
    if not isinstance(given.node, ast.Name):
        return None
    around = [
        node
        for node in ast.walk(given.module.tree)
        if isinstance(node, FunctionNode)
        and node.lineno <= given.node.lineno <= (node.end_lineno or node.lineno)
        and given.node.id in _parameters(node)
    ]
    return max(around, key=lambda node: node.lineno, default=None)


def _parameters(function: FunctionNode) -> list[str]:
    """The parameters a caller fills, in order."""
    arguments = function.args
    names = [item.arg for item in [*arguments.posonlyargs, *arguments.args]]
    return names[names[:1] in (["self"], ["cls"]) :] + [item.arg for item in arguments.kwonlyargs]


def _given_by_callers(given: _Given, calls: Sequence[SourceCall]) -> Iterator[_Given]:
    """``given`` itself, or for a parameter what each call of its function fills it with, followed through."""
    pending = [given]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        function = _parameter_of(current)
        callers = [call for call in calls if function is not None and call.name == function.name]
        if function is None or not callers:
            yield current
        elif id(current.node) not in seen:
            seen.add(id(current.node))
            name = cast("ast.Name", current.node).id
            position = _parameters(function).index(name)
            pending += [
                _Given(call.module, call.door, _argument(call.node, position, {name}) or call.node) for call in callers
            ]


def _resolved(name: str) -> Any:
    try:
        return pkgutil.resolve_name(name)
    except (ImportError, AttributeError, ValueError):
        # The name stands for nothing at import: the caller reports the job as one the source does not say.
        return None


def _value(given: _Given) -> Any:
    """What ``given`` stands for in its imported module, ``None`` where it stands for nothing there."""
    node = given.node
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Attribute) and node.attr in ("__name__", "__qualname__"):
        node = node.value
    if given.module.reads_an_import(node):
        return _resolved(given.module.dotted(node))
    return _resolved(f"{given.module.name}.{ast.unparse(node)}")


def _first_party_function(value: Any) -> Callable[..., Any] | None:
    """The function a job object runs: the object itself, a task's ``run``, or the function under a method."""
    function = getattr(value, "run", value)
    function = getattr(function, "__func__", function)
    return function if inspect.isfunction(function) and function.__module__.startswith(FIRST_PARTY) else None


def given_jobs(modules: Sequence[SourceModule]) -> list[GivenJob]:
    """Every job the ``modules`` of one backend plugin give; they are imported already.

    A job given as a parameter is the one each caller of the function gives. A job given by a text is the function
    of that name among the others, or the one the text is the dotted path of.
    """
    calls = source_calls(modules)
    own = {node.name for module in modules for node in ast.walk(module.tree) if isinstance(node, FunctionNode)}
    given = [item for module in modules for item in _given_by_definitions(module)]
    given += [
        item for call in calls for direct in _given_by_call(call, own) for item in _given_by_callers(direct, calls)
    ]
    values = [(item, _value(item)) for item in given]
    functions = [_first_party_function(value) for _, value in values]
    by_name = {function.__qualname__: function for function in functions if function is not None}
    return [
        GivenJob(
            by_name.get(value) or _first_party_function(_resolved(value)) if isinstance(value, str) else function,
            item.door,
            ast.unparse(item.node),
            f"{item.module.path}:{item.node.lineno}",
        )
        for (item, value), function in zip(values, functions, strict=True)
    ]
