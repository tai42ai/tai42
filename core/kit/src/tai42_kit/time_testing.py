"""How a test treats time: its waits, the window it watches, the clock it measures on, and the host-time rule's check.

Its waits are for what it caused; the window is how long an event it must not see is watched for.

A wait for something the test caused polls up to one generous bound, ``WAIT_TIMEOUT_S``, so it fails only
on a hang. A verdict on a duration the product keeps runs on a virtual clock, where the duration is exact
whatever the host's speed. :func:`host_time_break_lines` finds in a file, and :func:`host_time_breaks` in a tree,
the waits that take no bound, the waits and verdicts bounded on the host clock by a number, and the waits that
return silently at the one bound.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import selectors
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

__all__ = [
    "STAYS_CLEAR_S",
    "WAIT_TIMEOUT_S",
    "VirtualClockEventLoop",
    "condition_holds_within_bound",
    "condition_holds_within_bound_blocking",
    "host_time_break_lines",
    "host_time_breaks",
    "in_virtual_time",
    "park_until",
    "park_until_blocking",
    "park_until_first_done",
    "poll_until",
    "poll_until_blocking",
    "run_on_virtual_clock",
    "wait_reached",
]

# The seconds at which a timed wait for something the test caused fails. Such a wait returns as soon
# as it happens, so the bound costs a passing test nothing; it stands well above a run on a loaded
# host and below the suite's per-test timeout.
WAIT_TIMEOUT_S = 60

# The seconds an event the test must NOT see is watched for (``assert not fired.wait(STAYS_CLEAR_S)``). Every state the
# test asserts around the watch holds from before it, so a slower host only shortens the watch and never lengthens it.
# A watch is not a wait for something the test caused: that takes WAIT_TIMEOUT_S.
STAYS_CLEAR_S = 0.2

_POLL_INTERVAL_S = 0.01


async def condition_holds_within_bound(predicate: Callable[[], bool | Awaitable[bool]]) -> bool:
    """Ask ``predicate`` every 10 ms; whether it answered true before ``WAIT_TIMEOUT_S`` passed."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        answer = predicate()
        if not isinstance(answer, bool):
            answer = await answer
        if answer:
            return True
        await asyncio.sleep(_POLL_INTERVAL_S)
    return False


async def poll_until(predicate: Callable[[], bool | Awaitable[bool]]) -> None:
    """Ask ``predicate`` every 10 ms until it answers true; raise when ``WAIT_TIMEOUT_S`` passes first.

    Raises:
        AssertionError: ``predicate`` did not answer true within ``WAIT_TIMEOUT_S``.
    """
    if not await condition_holds_within_bound(predicate):
        raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")


async def wait_reached(event: asyncio.Event, what: str) -> None:
    """Wait for ``event``; raise when ``WAIT_TIMEOUT_S`` passes first, naming ``what`` never happened.

    Raises:
        AssertionError: ``event`` was not set within ``WAIT_TIMEOUT_S``.
    """
    try:
        await asyncio.wait_for(event.wait(), WAIT_TIMEOUT_S)
    except TimeoutError:
        raise AssertionError(f"{what} was never reached within {WAIT_TIMEOUT_S}s") from None


def condition_holds_within_bound_blocking(predicate: Callable[[], bool]) -> bool:
    """:func:`condition_holds_within_bound` for a caller off any event loop: it blocks the thread between asks."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(_POLL_INTERVAL_S)
    return False


def poll_until_blocking(predicate: Callable[[], bool]) -> None:
    """:func:`poll_until` for a caller off any event loop: it blocks the thread between asks.

    Raises:
        AssertionError: ``predicate`` did not answer true within ``WAIT_TIMEOUT_S``.
    """
    if not condition_holds_within_bound_blocking(predicate):
        raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")


async def park_until(released: asyncio.Event) -> None:
    """A stand-in's park: wait on ``released`` with no bound, as the product's own primitive would.

    The test that parked it releases it, or cancels it; a test's wait for something it caused is :func:`wait_reached`.
    """
    await released.wait()


def park_until_blocking(released: threading.Event) -> None:
    """:func:`park_until` for a stand-in on a worker thread."""
    released.wait()


async def park_until_first_done(tasks: Iterable[asyncio.Future[Any]]) -> set[asyncio.Future[Any]]:
    """A stand-in's park on the first of ``tasks`` to end, with no bound, as the product's own race would.

    Returns the tasks that ended.
    """
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    return done


class _Clock:
    """The loop's virtual time, in seconds, moved forward only by the selector's jumps."""

    def __init__(self) -> None:
        self.now = 0.0


class _JumpingSelector(selectors.DefaultSelector):
    """A selector that, instead of waiting ``timeout`` seconds for I/O, advances the virtual clock by it.

    It polls its descriptors without waiting first, so ready I/O (the loop's own wake-up
    pipe included) is served before any jump. With no timer scheduled (``timeout is None``)
    it waits for real I/O, as there is no deadline to jump to.
    """

    def __init__(self, clock: _Clock) -> None:
        super().__init__()
        self._clock = clock

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(0)
        if ready:
            return ready
        if timeout is None:
            return super().select(None)
        self._clock.now += timeout
        return []


class VirtualClockEventLoop(asyncio.SelectorEventLoop):
    """A selector event loop whose ``time()`` is virtual and jumps to each timer's deadline when idle.

    ``loop.time()`` starts at zero and moves only when every task is blocked on a timer, straight to
    that timer's deadline, so a sleep of 0.8 s takes exactly 0.8 s of loop time and no host time.
    The loop jumps only when no callback is ready and no I/O is pending: a wait on a thread or a
    socket cannot be fast-forwarded, as a pending timer would fire first.
    """

    def __init__(self) -> None:
        """Start the loop's clock at zero."""
        self._clock = _Clock()
        super().__init__(_JumpingSelector(self._clock))

    def time(self) -> float:
        """The loop's virtual time, in seconds."""
        return self._clock.now


def run_on_virtual_clock(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run ``scenario`` to completion on a fresh :class:`VirtualClockEventLoop`."""
    with asyncio.Runner(loop_factory=VirtualClockEventLoop) as runner:
        runner.run(scenario())


def in_virtual_time[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run the async ``test`` on the virtual clock loop, with ``time.time`` and ``time.monotonic`` on that clock too.

    Everything on the loop's timers and everything that reads ``time.time`` or ``time.monotonic``
    through the ``time`` module then shares one clock, which moves only by the waits made on it,
    whatever the host's speed. A clock imported by name (``from time import monotonic``) keeps the
    host's time.
    """

    @functools.wraps(test)
    def _run(*args: P.args, **kwargs: P.kwargs) -> None:
        async def _scenario() -> None:
            loop = asyncio.get_running_loop()
            started = time.time()
            with (
                patch.object(time, "time", lambda: started + loop.time()),
                patch.object(time, "monotonic", loop.time),
            ):
                await test(*args, **kwargs)

        run_on_virtual_clock(_scenario)

    return _run


# Each wait primitive the check reads, by its called name, with where its bound is passed: the index of
# the positional argument (``None``: keyword only) and the keyword.
_ATTRIBUTE_WAITS: dict[str, tuple[int | None, str]] = {
    "result": (0, "timeout"),
    "join": (0, "timeout"),
    "wait": (0, "timeout"),
    "communicate": (None, "timeout"),
}
_ASYNCIO_WAITS: dict[str, tuple[int | None, str]] = {
    "wait_for": (1, "timeout"),
    "wait": (None, "timeout"),
    "timeout": (0, "delay"),
}
# The wait primitives that wait with no bound when called with none; a bare ``.result()`` is not one, as
# asyncio spells its read of a done future the same way.
_UNBOUNDED_ATTRIBUTE_WAITS = frozenset({"join", "wait", "communicate"})
_TIME_CLOCKS = frozenset({"monotonic", "time", "perf_counter"})
_VIRTUAL_DECORATOR = "in_virtual_time"
_VIRTUAL_RUNNER = "run_on_virtual_clock"
# The modules whose members the check reads by their qualified name, ``<module>.<member>``.
_READ_MODULES = frozenset({"asyncio", "time"})


def _leaf_name(node: ast.expr) -> str | None:
    """A name spelled without its qualifier: ``x`` and ``m.x`` both give ``x``; another expression gives ``None``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _asyncio_function(func: ast.expr) -> str | None:
    """The ``asyncio`` function ``func`` spells (``asyncio.wait`` gives ``wait``), else ``None``."""
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "asyncio":
        return func.attr
    return None


class _OneSpelling(ast.NodeTransformer):
    """Respells each name a file's imports give a module of ``_READ_MODULES``, or its member, as the check reads it.

    A module reads as ``<module>`` and a member as ``<module>.<member>``:
    ``import asyncio as a`` makes ``a`` read as ``asyncio``; ``from asyncio import wait as w`` makes ``w`` read as
    ``asyncio.wait``. An import inside a function counts for the whole file.
    """

    def __init__(self, module: ast.Module) -> None:
        self._modules: dict[str, str] = {}
        self._members: dict[str, tuple[str, str]] = {}
        for node in ast.walk(module):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in _READ_MODULES:
                        self._modules[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module in _READ_MODULES:
                for alias in node.names:
                    self._members[alias.asname or alias.name] = (node.module, alias.name)

    @property
    def respells(self) -> bool:
        """Whether some name of the file reads otherwise than it is spelled."""
        return bool(self._members) or any(name != module for name, module in self._modules.items())

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if node.id in self._modules:
            return ast.copy_location(ast.Name(id=self._modules[node.id], ctx=node.ctx), node)
        if node.id in self._members:
            module, member = self._members[node.id]
            spelled = ast.Attribute(value=ast.Name(id=module, ctx=ast.Load()), attr=member, ctx=node.ctx)
            return ast.copy_location(spelled, node)
        return node


def _is_literal_seconds(node: ast.expr) -> bool:
    """Whether ``node`` is a nonzero number written out, or an expression over such numbers alone."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float) and not isinstance(node.value, bool) and node.value != 0
    if isinstance(node, ast.UnaryOp):
        return _is_literal_seconds(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_literal_seconds(node.left) and _is_literal_seconds(node.right)
    return False


def _is_loop(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):
        return _leaf_name(node.func) in ("get_running_loop", "get_event_loop")
    name = _leaf_name(node)
    return name is not None and "loop" in name.lower()


def _is_clock_call(node: ast.expr) -> bool:
    """Whether ``node`` calls a clock: ``time.monotonic``, ``time.time``, ``time.perf_counter`` or ``<loop>.time``.

    A loop is a name or an attribute that says ``loop``, or ``asyncio.get_running_loop()`` itself.
    """
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)) or node.args:
        return False
    receiver = node.func.value
    if isinstance(receiver, ast.Name) and receiver.id == "time":
        return node.func.attr in _TIME_CLOCKS
    return node.func.attr == "time" and _is_loop(receiver)


def _is_elapsed(node: ast.expr, elapsed_names: frozenset[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in elapsed_names
    return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub) and _is_clock_call(node.left)


def _wait_bound(call: ast.Call) -> ast.expr | None:
    """The bound passed to ``call`` where it is a wait primitive, else ``None``."""
    func = call.func
    if not isinstance(func, ast.Attribute):
        return None
    asyncio_function = _asyncio_function(func)
    if asyncio_function is not None:
        position, keyword = _ASYNCIO_WAITS.get(asyncio_function, (None, ""))
    elif func.attr in _ATTRIBUTE_WAITS:
        position, keyword = _ATTRIBUTE_WAITS[func.attr]
    else:
        return None
    for argument in call.keywords:
        if keyword and argument.arg == keyword:
            return argument.value
    if position is not None and len(call.args) > position:
        return call.args[position]
    return None


def _waits_with_no_bound(call: ast.Call, function: str | None) -> bool:
    """Whether ``call`` is a wait primitive given no bound.

    A wait on a fresh ``Event()`` waits for nothing; ``super().<name>()`` inside a method named ``<name>`` is the
    override's delegation to its parent, not a call of a wait primitive.
    """
    func = call.func
    if not isinstance(func, ast.Attribute) or _wait_bound(call) is not None:
        return False
    asyncio_function = _asyncio_function(func)
    if asyncio_function is not None:
        return asyncio_function == "wait"
    receiver = func.value
    if isinstance(receiver, ast.Call) and _leaf_name(receiver.func) == "Event":
        return False
    if isinstance(receiver, ast.Call) and _leaf_name(receiver.func) == "super" and func.attr == function:
        return False
    return func.attr in _UNBOUNDED_ATTRIBUTE_WAITS


def _joins_to_the_bound(wait: ast.Call, bound: ast.expr | None) -> bool:
    """Whether ``wait`` is a ``.join`` given ``WAIT_TIMEOUT_S``, where a thread's or process's join returns silently."""
    return (
        isinstance(wait.func, ast.Attribute)
        and wait.func.attr == "join"
        and bound is not None
        and _leaf_name(bound) == "WAIT_TIMEOUT_S"
    )


def _throws_away_a_bounded_asyncio_wait(statement: ast.Expr) -> bool:
    """Whether ``statement`` is an ``asyncio.wait`` given a bound, its ``(done, pending)`` thrown away."""
    value = statement.value.value if isinstance(statement.value, ast.Await) else statement.value
    return _is_bounding_call(value, ("wait",))


def _wait_passed_by_reference(call: ast.Call) -> ast.Call:
    """``call`` read as the wait it runs on a thread; any other call as it is.

    ``to_thread(x.wait, *a)`` and ``run_in_executor(e, x.wait, *a)`` are read as ``x.wait(*a)``.
    """
    position = {"to_thread": 0, "run_in_executor": 1}.get(_leaf_name(call.func) or "")
    if position is None or len(call.args) <= position:
        return call
    waited = call.args[position]
    if not (isinstance(waited, ast.Attribute) and waited.attr in _ATTRIBUTE_WAITS):
        return call
    return ast.Call(func=waited, args=call.args[position + 1 :], keywords=call.keywords, lineno=call.lineno)


def _is_bounding_call(node: ast.AST, names: tuple[str, ...]) -> bool:
    """Whether ``node`` calls ``asyncio.<name>`` for one of ``names``, given a bound."""
    return isinstance(node, ast.Call) and _asyncio_function(node.func) in names and _wait_bound(node) is not None


def _opens_a_timeout_block(node: ast.AST) -> bool:
    """Whether ``node`` is a ``with`` block of ``asyncio.timeout`` given a bound."""
    return isinstance(node, ast.With | ast.AsyncWith) and any(
        _is_bounding_call(item.context_expr, ("timeout",)) for item in node.items
    )


def _awaited_parts(node: ast.AST) -> list[ast.AST]:
    """The children an ``await`` at or above ``node`` reaches through calls alone.

    An ``await``'s operand; a call's arguments, by position or keyword.
    """
    if isinstance(node, ast.Await):
        return [node.value]
    if isinstance(node, ast.Call):
        return [*node.args, *node.keywords]
    if isinstance(node, ast.keyword):
        return [node.value]
    return []


def _caps_elapsed(left: ast.expr, op: ast.cmpop, right: ast.expr, elapsed_names: frozenset[str]) -> bool:
    """Whether ``left op right`` caps an elapsed time at a literal from above, or pins it to one."""
    if isinstance(op, ast.Eq | ast.NotEq):
        return (_is_elapsed(left, elapsed_names) and _is_literal_seconds(right)) or (
            _is_literal_seconds(left) and _is_elapsed(right, elapsed_names)
        )
    if isinstance(op, ast.Lt | ast.LtE):
        return _is_elapsed(left, elapsed_names) and _is_literal_seconds(right)
    if isinstance(op, ast.Gt | ast.GtE):
        return _is_literal_seconds(left) and _is_elapsed(right, elapsed_names)
    return False


def _runs_on_virtual_clock(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if any(_leaf_name(decorator) == _VIRTUAL_DECORATOR for decorator in function.decorator_list):
        return True
    return any(isinstance(node, ast.Call) and _leaf_name(node.func) == _VIRTUAL_RUNNER for node in ast.walk(function))


def _names_bound(nodes: Iterable[ast.AST], is_value: Callable[[ast.expr], bool]) -> dict[str, int]:
    """Each name ``nodes`` bind to a value ``is_value`` accepts, with the line that binds it."""
    names: dict[str, int] = {}
    for node in nodes:
        if isinstance(node, ast.Assign) and is_value(node.value):
            names.update({target.id: node.lineno for target in node.targets if isinstance(target, ast.Name)})
        elif (
            isinstance(node, ast.AnnAssign | ast.NamedExpr)
            and node.value is not None
            and isinstance(node.target, ast.Name)
            and is_value(node.value)
        ):
            names[node.target.id] = node.lineno
    return names


def _elapsed_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """The names ``function`` binds to an elapsed time read off the clock."""
    return frozenset(_names_bound(ast.walk(function), lambda value: _is_elapsed(value, frozenset())))


def _is_deadline(node: ast.expr) -> bool:
    """Whether ``node`` is ``<clock>() + N``, ``N`` a number written out."""
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Add)
        and (
            (_is_clock_call(node.left) and _is_literal_seconds(node.right))
            or (_is_literal_seconds(node.left) and _is_clock_call(node.right))
        )
    )


def _own_nodes(statements: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Every node of ``statements``, the bodies of the functions they define left out."""
    pending: list[ast.AST] = list(statements)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))


def _deadline_lines(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[int]:
    """The lines where ``function`` sets a deadline ``<clock>() + N`` it then reads the clock against.

    A ``<clock>() + N`` handed on as a value, never set against the clock here, is a time the test
    gives the product, not a deadline it waits to.
    """
    nodes = list(_own_nodes(function.body))
    deadlines = _names_bound(nodes, _is_deadline)
    for node in nodes:
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
            operands = [node.left, node.right]
        else:
            continue
        if any(_is_clock_call(operand) for operand in operands):
            yield from (
                deadlines[operand.id]
                for operand in operands
                if isinstance(operand, ast.Name) and operand.id in deadlines
            )


def _is_sleep(node: ast.expr) -> bool:
    if isinstance(node, ast.Await):
        node = node.value
    return isinstance(node, ast.Call) and _leaf_name(node.func) == "sleep"


def _only_waits(statements: list[ast.stmt]) -> bool:
    """Whether every statement is a sleep, an assert, a ``pass``, an assignment, an exit, or a branch of such alone."""
    for statement in statements:
        if isinstance(statement, ast.If):
            if not (_only_waits(statement.body) and _only_waits(statement.orelse)):
                return False
        elif isinstance(statement, ast.Try):
            branches = [statement.body, statement.orelse, statement.finalbody, *(h.body for h in statement.handlers)]
            if not all(_only_waits(branch) for branch in branches):
                return False
        elif isinstance(statement, ast.Expr):
            if not (_is_sleep(statement.value) or isinstance(statement.value, ast.NamedExpr)):
                return False
        elif not isinstance(
            statement,
            ast.Assert
            | ast.Pass
            | ast.Assign
            | ast.AugAssign
            | ast.AnnAssign
            | ast.Break
            | ast.Continue
            | ast.Return
            | ast.Raise,
        ):
            return False
    return True


def _is_poll(loop: ast.While | ast.For | ast.AsyncFor) -> bool:
    """Whether ``loop`` polls with no bound: it sleeps, has an exit, does nothing else and reads no clock."""
    condition = [loop.test] if isinstance(loop, ast.While) else []
    body = list(_own_nodes(loop.body))
    runs_on = bool(condition) and not (isinstance(condition[0], ast.Constant) and condition[0].value is True)
    exits = runs_on or any(isinstance(node, ast.Break | ast.Return | ast.Raise) for node in body)
    calls = [node for node in [*body, *_own_nodes(condition)] if isinstance(node, ast.Call)]
    return (
        exits
        and _only_waits(loop.body)
        and any(isinstance(node, ast.Call) and _is_sleep(node) for node in body)
        and not any(_is_clock_call(call) for call in calls)
    )


def _awaits_its_sleep(loop: ast.While | ast.For | ast.AsyncFor) -> bool:
    """Whether ``loop`` yields to the event loop at its sleep, where an ``asyncio.timeout`` block can end it."""
    return any(isinstance(node, ast.Await) and _is_sleep(node.value) for node in _own_nodes(loop.body))


@dataclass(frozen=True)
class _Reach:
    """What bounds a node from above it in its function.

    ``bounded``: an argument of ``asyncio.wait_for`` given a bound. ``in_timeout``: inside an ``asyncio.timeout``
    block given a bound, which ends only what yields to the event loop. ``awaited``: reached from an ``await``
    through calls alone.
    """

    function: str | None = None
    bounded: bool = False
    in_timeout: bool = False
    awaited: bool = False


def _call_breaks(call: ast.Call, reach: _Reach) -> bool:
    """Whether ``call``, reached as ``reach`` says, is a wait with no bound or one bounded by a number."""
    wait = _wait_passed_by_reference(call)
    bound = _wait_bound(wait)
    bounded = reach.bounded or (reach.in_timeout and reach.awaited)
    return (
        (bound is not None and _is_literal_seconds(bound))
        or _joins_to_the_bound(wait, bound)
        or (not bounded and _waits_with_no_bound(wait, reach.function))
    )


def _breaks(node: ast.stmt | ast.expr, elapsed_names: frozenset[str], reach: _Reach) -> bool:
    """Whether ``node`` itself, reached as ``reach`` says, breaks the host-time rule."""
    if isinstance(node, ast.Call):
        return _call_breaks(node, reach)
    if isinstance(node, ast.Expr):
        return _throws_away_a_bounded_asyncio_wait(node)
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        return any(
            _caps_elapsed(left, op, right, elapsed_names)
            for left, op, right in zip(operands, node.ops, operands[1:], strict=False)
        )
    if isinstance(node, ast.While | ast.For | ast.AsyncFor):
        return not (reach.bounded or (reach.in_timeout and _awaits_its_sleep(node))) and _is_poll(node)
    return False


def _break_lines_below(node: ast.AST, elapsed_names: frozenset[str], reach: _Reach) -> Iterator[int]:
    """The lines of ``node`` and below it that break the host-time rule; a function on the virtual clock has none."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        if _runs_on_virtual_clock(node):
            return
        elapsed_names = elapsed_names | _elapsed_names(node)
        reach = _Reach(function=node.name)
        yield from _deadline_lines(node)
    elif isinstance(node, ast.stmt | ast.expr) and _breaks(node, elapsed_names, reach):
        yield node.lineno
    bounded = reach.bounded or _is_bounding_call(node, ("wait_for",))
    in_timeout = reach.in_timeout or _opens_a_timeout_block(node)
    awaited = {id(part) for part in _awaited_parts(node)} if reach.awaited or isinstance(node, ast.Await) else set()
    for child in ast.iter_child_nodes(node):
        child_reach = _Reach(
            function=reach.function, bounded=bounded, in_timeout=in_timeout, awaited=id(child) in awaited
        )
        yield from _break_lines_below(child, elapsed_names, child_reach)


def host_time_break_lines(path: Path) -> list[int]:
    """The lines of the Python file at ``path`` that break the host-time rule, in order.

    A break is a wait with no bound; a wait or a verdict bounded on the host clock by a number written out; or a wait
    that returns silently at the one bound (a ``.join`` given ``WAIT_TIMEOUT_S``; an ``asyncio.wait`` given a bound
    whose result is thrown away). A name is read by the module it comes from however the file spells it
    (``import asyncio as x``, ``from asyncio import wait``), and a bound by its name without its qualifier.

    A wait with no bound is a call of ``.wait``, ``.join``, ``.communicate`` or ``asyncio.wait`` given no
    bound, awaited or not, outside ``asyncio.wait_for`` given one; or a poll: a loop that sleeps, has an exit
    (a ``while`` condition other than ``True``, a ``break``, ``return`` or ``raise``), does nothing else
    (asserts, assignments and branches of those aside) and reads no clock. An ``asyncio.timeout`` block given
    a bound ends only what yields to the event loop: a wait an ``await`` reaches through calls alone, and a
    poll whose sleep is awaited. A wait primitive handed by reference to ``to_thread`` or ``run_in_executor``
    is read as that wait, called with the arguments handed after it. A wait on a fresh ``Event()`` waits for
    nothing, and ``super().<name>()`` inside a method named ``<name>`` is the override's delegation, not a wait;
    :func:`wait_reached`, :func:`poll_until` and :func:`poll_until_blocking` are the named waits, and
    :func:`park_until`, :func:`park_until_blocking` and :func:`park_until_first_done` the named parks. A bare
    ``.result()`` is not read: asyncio spells a read of a done future the same way. An ``await`` of a task or a
    future, a queue's ``get`` and an ``async for`` are not read either.

    A ``.join`` given ``WAIT_TIMEOUT_S`` is a break: a thread's or a process's join returns silently at its bound,
    so the wait for its end is ``poll_until_blocking(lambda: not thread.is_alive())``. An ``asyncio.wait`` given a
    bound whose ``(done, pending)`` is thrown away is a break for the same reason; a ``.wait`` given the bound whose
    answer is thrown away is not read, as ``Popen.wait`` and ``Barrier.wait``, which raise at theirs, are spelled the
    same.

    A number written out is the bound of a wait primitive (``.result``, ``.join``, ``.wait``,
    ``.communicate``; ``asyncio.wait_for``, ``asyncio.wait``, ``asyncio.timeout``), the addend of a
    ``<clock>() + N`` deadline the test reads the clock against, or the upper bound of an elapsed time
    ``<clock>() - x``, or of a name bound to one, compared with a number; a zero bound waits for nothing.

    A site inside a function decorated ``in_virtual_time``, or inside one that calls ``run_on_virtual_clock``,
    runs on the virtual clock, where a bound is a verdict on product time, and is no site.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    spelling = _OneSpelling(tree)
    if spelling.respells:
        tree = spelling.visit(tree)
    return sorted(set(_break_lines_below(tree, frozenset(), _Reach())))


def host_time_breaks(root: Path) -> list[str]:
    """Every ``<path>:<line>`` under ``root`` that breaks the host-time rule (:func:`host_time_break_lines`)."""
    return [
        f"{path.relative_to(root)}:{line}"
        for path in sorted(root.rglob("*.py"))
        for line in host_time_break_lines(path)
    ]
