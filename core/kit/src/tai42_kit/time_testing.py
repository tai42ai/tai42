"""How a test treats time: its waits for what it caused, the clock it measures a duration on, and the check of both.

A wait for something the test caused polls up to one generous bound, ``WAIT_TIMEOUT_S``, so it fails only
on a hang. A verdict on a duration the product keeps runs on a virtual clock, where the duration is exact
whatever the host's speed. :func:`literal_host_time_bounds` finds the waits and verdicts that break either.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import selectors
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

__all__ = [
    "WAIT_TIMEOUT_S",
    "VirtualClockEventLoop",
    "condition_holds_within_bound",
    "in_virtual_time",
    "literal_host_time_bounds",
    "poll_until",
    "poll_until_blocking",
    "run_on_virtual_clock",
    "wait_reached",
]

# The seconds at which a timed wait for something the test caused fails. Such a wait returns as soon
# as it happens, so the bound costs a passing test nothing; it stands well above a run on a loaded
# host and below the suite's per-test timeout.
WAIT_TIMEOUT_S = 60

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


def poll_until_blocking(predicate: Callable[[], bool]) -> None:
    """:func:`poll_until` for a caller off any event loop: it blocks the thread between asks.

    Raises:
        AssertionError: ``predicate`` did not answer true within ``WAIT_TIMEOUT_S``.
    """
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(_POLL_INTERVAL_S)
    raise AssertionError(f"condition not met within {WAIT_TIMEOUT_S}s")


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
_TIME_CLOCKS = frozenset({"monotonic", "time", "perf_counter"})
_VIRTUAL_DECORATOR = "in_virtual_time"
_VIRTUAL_RUNNER = "run_on_virtual_clock"


def _called_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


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
        return _called_name(node.func) in ("get_running_loop", "get_event_loop")
    name = _called_name(node)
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
    if isinstance(func.value, ast.Name) and func.value.id == "asyncio":
        position, keyword = _ASYNCIO_WAITS.get(func.attr, (None, ""))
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
    if any(_called_name(decorator) == _VIRTUAL_DECORATOR for decorator in function.decorator_list):
        return True
    return any(isinstance(node, ast.Call) and _called_name(node.func) == _VIRTUAL_RUNNER for node in ast.walk(function))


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


def _own_nodes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.AST]:
    """Every node of ``function``'s body, the bodies of the functions it defines left out."""
    pending: list[ast.AST] = list(function.body)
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
    nodes = list(_own_nodes(function))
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


def _host_time_bound_lines(node: ast.AST, elapsed_names: frozenset[str], on_virtual_clock: bool) -> Iterator[int]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        on_virtual_clock = on_virtual_clock or _runs_on_virtual_clock(node)
        elapsed_names = elapsed_names | _elapsed_names(node)
        if not on_virtual_clock:
            yield from _deadline_lines(node)
    elif not on_virtual_clock:
        if isinstance(node, ast.Call):
            bound = _wait_bound(node)
            if bound is not None and _is_literal_seconds(bound):
                yield node.lineno
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if any(
                _caps_elapsed(left, op, right, elapsed_names)
                for left, op, right in zip(operands, node.ops, operands[1:], strict=False)
            ):
                yield node.lineno
    for child in ast.iter_child_nodes(node):
        yield from _host_time_bound_lines(child, elapsed_names, on_virtual_clock)


def literal_host_time_bounds(root: Path) -> list[str]:
    """Every ``<path>:<line>`` under ``root`` where a number written out bounds a wait or a duration on the host clock.

    A site is the bound of a wait primitive (``.result``, ``.join``, ``.wait``, ``.communicate``;
    ``asyncio.wait_for``, ``asyncio.wait``, ``asyncio.timeout``), the addend of a ``<clock>() + N``
    deadline the test reads the clock against, or the upper bound of an elapsed time ``<clock>() - x``,
    or of a name bound to one, compared with a number. A site inside a function decorated
    ``in_virtual_time``, or inside one that calls ``run_on_virtual_clock``, runs on the virtual clock
    and is no site; a zero bound waits for nothing.
    """
    sites: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(root)
        sites.extend(
            f"{relative}:{line}"
            for line in sorted(set(_host_time_bound_lines(tree, frozenset(), on_virtual_clock=False)))
        )
    return sites
