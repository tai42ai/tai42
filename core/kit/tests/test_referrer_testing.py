"""What keeps an object alive is named: the task with its coroutine and line, the timer with its callback, the
module attribute, and a holder no object stands for. A chain through an excused referrer is left out, at most
six chains are named, and no value a holder carries is shown."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import sys
import types
import weakref
from collections.abc import Callable, Coroutine

import pytest

from tai42_kit.referrer_testing import referrer_chains
from tai42_kit.time_testing import park_until

from ._event_loops import on_every_loop

_SECRET = "a-value-no-chain-shows"
_NAME = f"{__name__}._Surface"

_request: contextvars.ContextVar[dict[str, object]] = contextvars.ContextVar("_request")


class _Surface:
    pass


def _surface_in_a_context() -> tuple[weakref.ref[_Surface], contextvars.Context]:
    surface = _Surface()
    context = contextvars.copy_context()
    context.run(_request.set, {"app": surface, "authorization": _SECRET})
    return weakref.ref(surface), context


def _chains(surface: weakref.ref[_Surface]) -> list[str]:
    alive = surface()
    assert alive is not None
    chains = referrer_chains(alive)
    assert _SECRET not in str(chains)
    return chains


def _run(scenario: Coroutine[object, object, None], loop_factory: Callable[[], asyncio.AbstractEventLoop]) -> None:
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(scenario)


async def _parked(released: asyncio.Event) -> None:
    await park_until(released)


def _on_timer(_argument: str) -> None:
    pass


@on_every_loop
def test_a_task_is_named_with_its_coroutine_and_line(loop_factory: Callable[[], asyncio.AbstractEventLoop]) -> None:
    async def scenario() -> None:
        surface, context = _surface_in_a_context()
        released = asyncio.Event()
        task = asyncio.create_task(_parked(released), name="holder", context=context)
        del context
        await asyncio.sleep(0)
        chains = _chains(surface)
        released.set()
        await task
        line = _parked.__code__.co_firstlineno + 1
        assert any(
            chain.startswith(f"{_NAME} <- builtins.dict <- ")
            and chain.endswith(f" <- task holder of coroutine _parked ({__file__}:{line})")
            for chain in chains
        ), chains

    _run(scenario(), loop_factory)


@on_every_loop
@pytest.mark.parametrize(
    "callback",
    [pytest.param(_on_timer, id="function"), pytest.param(functools.partial(_on_timer), id="partial")],
)
def test_a_timer_is_named_with_its_callback(
    loop_factory: Callable[[], asyncio.AbstractEventLoop], callback: Callable[[str], None]
) -> None:
    async def scenario() -> None:
        surface, context = _surface_in_a_context()
        timer = asyncio.get_running_loop().call_later(60, callback, _SECRET, context=context)
        del context
        [chain] = _chains(surface)
        timer.cancel()
        assert chain.startswith(f"{_NAME} <- builtins.dict <- "), chain
        assert chain.endswith("TimerHandle calling _on_timer"), chain

    _run(scenario(), loop_factory)


def test_a_module_attribute_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    surface = _Surface()
    monkeypatch.setattr(sys.modules[__name__], "_kept", [surface], raising=False)

    assert referrer_chains(surface) == [f"{_NAME} <- builtins.list <- module {__name__} attribute _kept"]


def test_a_holder_no_object_stands_for_is_said() -> None:
    surface = _Surface()

    assert referrer_chains(surface) == [f"{_NAME} <- no object: a running function or native code"]


def test_a_chain_through_an_excused_referrer_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    surface = _Surface()
    excused = [surface]
    monkeypatch.setattr(sys.modules[__name__], "_excused", excused, raising=False)
    monkeypatch.setattr(sys.modules[__name__], "_kept", (surface,), raising=False)

    assert referrer_chains(surface, is_excused=lambda obj: obj is excused) == [
        f"{_NAME} <- builtins.tuple <- module {__name__} attribute _kept"
    ]


def test_at_most_six_chains_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    surface = _Surface()
    for number in range(8):
        module = types.ModuleType(f"keeper_{number}")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        monkeypatch.setattr(module, "kept", surface, raising=False)

    assert len(referrer_chains(surface)) == 6
