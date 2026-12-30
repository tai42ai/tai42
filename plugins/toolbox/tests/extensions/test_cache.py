"""Tests for the ``cache`` tool extension."""

import asyncio
import inspect
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

import mcp.types
import pytest
from fastmcp.exceptions import ValidationError
from fastmcp.tools import FunctionTool
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.connectors.call import bound_call_connection, call_connection
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.extensions import ExtensionKind
from tai42_contract.interactions import ParkSignal, ResumeBuffered, ResumeHandedOff, SuspendedInteraction
from tai42_contract.states import StateContext
from tai42_contract.states.context import current_state_context, state_context
from tai42_kit.utils.data import tool_has_error

import tai42_toolbox.extensions.cache as cache_module
from tai42_toolbox._internal.extensions import cache_store
from tai42_toolbox.extensions.cache import cache


def _tool(text: str) -> str:
    return text


def test_registers_as_wrapper_named_cache(capture_registration):
    # No body-locality requirement: the process-local store costs cross-process
    # hits under a relocating extension but never a wrong result.
    assert capture_registration(cache_module) == [("cache", ExtensionKind.WRAPPER, False)]


def test_wraps_a_tool_ending_in_var_keyword():
    # The exp control kwarg must be inserted before a trailing **kwargs so
    # signature construction stays valid for such tools.
    def tool(text: str, **kwargs: object) -> str:
        return text

    composed = inspect.signature(cache(tool, "tool", "desc"))
    names = list(composed.parameters)

    assert names[-1] == "kwargs"
    assert composed.parameters["exp"].kind is inspect.Parameter.KEYWORD_ONLY


def test_reserved_params_value():
    assert cache.reserved_params == frozenset({"exp"})


def test_composed_signature_is_original_plus_exp():
    original = inspect.signature(_tool)
    composed = inspect.signature(cache(_tool, "tool", "desc"))

    original_names = set(original.parameters)
    composed_names = set(composed.parameters)

    assert original_names <= composed_names
    assert composed_names - original_names == {"exp"}
    assert composed.parameters["exp"].kind is inspect.Parameter.KEYWORD_ONLY
    # The wrapped tool's own parameter is presented unchanged.
    assert composed.parameters["text"].annotation is str


def test_a_refused_argument_is_told_under_the_tools_name():
    branch = cache(_tool, "some-tool", "desc")
    with pytest.raises(ValidationError, match=r"call\[some_tool\]"):
        asyncio.run(FunctionTool.from_function(branch).run({"text": 1}))


def test_the_loop_goes_on_while_a_plain_tool_blocks():
    released = threading.Event()

    def tool() -> bool:
        return released.wait(timeout=5)

    cached = cache(tool, "tool", "desc")

    async def run() -> bool:
        asyncio.get_running_loop().call_soon(released.set)
        return await cached()

    assert asyncio.run(run()) is True


def test_hit_miss_and_expiry(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(cache_store.time, "monotonic", lambda: clock["now"])

    calls = 0

    async def backing(text: str) -> str:
        nonlocal calls
        calls += 1
        return text.upper()

    cached = cache(backing, "backing", "desc")

    async def scenario() -> None:
        nonlocal calls
        # Miss: computes and stores with a 10s TTL (expire at 1010).
        assert await cached("hi", exp=10) == "HI"
        assert calls == 1

        # Hit within the TTL: no recompute.
        clock["now"] = 1005.0
        assert await cached("hi", exp=10) == "HI"
        assert calls == 1

        # Past the TTL: the entry expired, so it recomputes.
        clock["now"] = 1020.0
        assert await cached("hi", exp=10) == "HI"
        assert calls == 2

    asyncio.run(scenario())


def test_error_result_is_not_cached_and_is_returned(monkeypatch):
    # A failed tool arrives as an MCP ``isError`` result (the platform returns it, it does not
    # raise). It must NOT be cached: a re-send within the TTL must RE-EXECUTE (the tool may be
    # back), and the error is returned loudly on the failing call, never swallowed.
    clock = {"now": 1000.0}
    monkeypatch.setattr(cache_store.time, "monotonic", lambda: clock["now"])

    calls = 0

    async def backing(text: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return mcp.types.CallToolResult(
                isError=True, content=[mcp.types.TextContent(type="text", text="upstream unavailable")]
            )
        return {"ok": text}

    cached = cache(backing, "backing", "desc")

    async def scenario() -> None:
        nonlocal calls
        # First call errors: the error result is returned (loud), not swallowed.
        first = await cached("hi", exp=30)
        assert calls == 1
        assert tool_has_error(first)

        # Re-send within the TTL: the error was not stored, so the backing re-executes
        # (the tool has recovered) and the success result is returned.
        clock["now"] = 1005.0
        second = await cached("hi", exp=30)
        assert calls == 2
        assert not tool_has_error(second)
        assert second == {"ok": "hi"}

        # The recovered success IS cached: a third call within its TTL does not recompute.
        clock["now"] = 1010.0
        third = await cached("hi", exp=30)
        assert calls == 2
        assert third == {"ok": "hi"}

    asyncio.run(scenario())


def test_an_awaitable_a_plain_tool_returns_is_awaited_and_its_result_cached():
    calls = 0

    async def answer(text: str) -> str:
        nonlocal calls
        calls += 1
        return text.upper()

    def backing(text: str):
        return answer(text)

    cached = cache(backing, "backing", "desc")

    async def scenario() -> list[str]:
        return [await cached("hi"), await cached("hi")]

    assert asyncio.run(scenario()) == ["HI", "HI"]
    assert calls == 1


def test_single_flight_runs_backing_once():
    calls = 0

    async def scenario() -> None:
        nonlocal calls
        entered = asyncio.Event()
        release = asyncio.Event()

        async def backing(text: str) -> str:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return text.upper()

        cached = cache(backing, "backing", "desc")

        first = asyncio.create_task(cached("hi"))
        # Wait until the first caller is inside the backing call (holding the key lock).
        await entered.wait()
        second = asyncio.create_task(cached("hi"))
        # Let the second caller reach and park on the held key lock.
        await asyncio.sleep(0)

        release.set()
        results = await asyncio.gather(first, second)

        assert results == ["HI", "HI"]

    asyncio.run(scenario())
    # The second caller read the freshly written value instead of re-running.
    assert calls == 1


def test_cached_none_is_a_hit_not_a_miss():
    # A stored ``None`` must read back as a hit, not be mistaken for a miss (the
    # MISS sentinel is distinct from any real value), so the backing runs once.
    calls = 0

    async def backing(text: str) -> None:
        nonlocal calls
        calls += 1
        return None

    cached = cache(backing, "backing", "desc")

    async def scenario() -> None:
        assert await cached("hi") is None
        assert await cached("hi") is None

    asyncio.run(scenario())
    assert calls == 1


@contextmanager
def _acting_as(user_id: str) -> Iterator[None]:
    interactions = SimpleNamespace(current_fire_identity=lambda: (user_id, ""))
    with tai42_app.bound(SimpleNamespace(interactions=interactions)):
        yield


def test_two_secrets_never_share_a_result():
    async def backing(token: SecretStr) -> str:
        return f"made for {token.get_secret_value()}"

    cached = cache(backing, "backing", "desc")

    async def scenario() -> list[str]:
        return [await cached(SecretStr("one")), await cached(SecretStr("two"))]

    assert asyncio.run(scenario()) == ["made for one", "made for two"]


def test_two_people_never_share_a_result():
    calls: list[str] = []

    async def backing(text: str) -> str:
        identity = tai42_app.interactions.current_fire_identity()
        assert identity is not None
        calls.append(identity[0])
        return f"made for {identity[0]}"

    cached = cache(backing, "backing", "desc")

    async def scenario() -> list[str]:
        answers = []
        for user_id in ("alice", "bob", "alice"):
            with _acting_as(user_id):
                answers.append(await cached("hi"))
        return answers

    assert asyncio.run(scenario()) == ["made for alice", "made for bob", "made for alice"]
    assert calls == ["alice", "bob"]


def test_two_sessions_of_one_person_never_share_a_result():
    calls: list[str | None] = []

    async def backing(text: str) -> str:
        context = current_state_context()
        thread = None if context is None else context.thread
        calls.append(thread)
        return f"made in {thread}"

    cached = cache(backing, "backing", "desc")

    async def scenario() -> list[str]:
        answers = [await cached("hi")]
        for thread in ("first", "second", "first"):
            with state_context(StateContext(door="chat", candidates=None, thread=thread)):
                answers.append(await cached("hi"))
        return answers

    assert asyncio.run(scenario()) == ["made in None", "made in first", "made in second", "made in first"]
    assert calls == [None, "first", "second"]


def test_two_connections_of_one_person_never_share_a_result():
    calls: list[str] = []

    async def backing(text: str) -> str:
        calls.append(call_connection().id)
        return f"read with {call_connection().id}"

    cached = cache(backing, "backing", "desc")

    async def scenario() -> list[str]:
        answers = []
        for connection_id in ("work", "home", "work"):
            with bound_call_connection(ResolvedConnection.model_construct(id=connection_id)):
                answers.append(await cached("hi"))
        return answers

    assert asyncio.run(scenario()) == ["read with work", "read with home", "read with work"]
    assert calls == ["work", "home"]


@pytest.mark.parametrize(
    "park",
    [
        SuspendedInteraction(interaction_id="ask-1"),
        ResumeBuffered(remaining_ids=["ask-1"]),
        ResumeHandedOff(),
    ],
    ids=["suspended", "buffered", "handed-off"],
)
def test_a_pause_is_not_kept_and_the_answer_after_it_is(park: ParkSignal):
    returns: list[object] = [park, "answered", "never read"]
    calls = 0

    async def backing(text: str) -> object:
        nonlocal calls
        calls += 1
        return returns[calls - 1]

    cached = cache(backing, "backing", "desc")

    async def scenario() -> list[object]:
        return [await cached("hi") for _ in range(3)]

    assert asyncio.run(scenario()) == [park, "answered", "answered"]
    assert calls == 2


def test_a_cancelled_waiter_leaves_later_equal_calls_waiting():
    calls = 0

    async def scenario() -> list[str]:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def backing(text: str) -> str:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return text.upper()

        cached = cache(backing, "backing", "desc")

        first = asyncio.create_task(cached("hi"))
        await entered.wait()
        cancelled = asyncio.create_task(cached("hi"))
        await asyncio.sleep(0)
        cancelled.cancel()
        await asyncio.wait([cancelled])
        third = asyncio.create_task(cached("hi"))
        await asyncio.sleep(0)

        release.set()
        return [await first, await third]

    assert asyncio.run(scenario()) == ["HI", "HI"]
    assert calls == 1
