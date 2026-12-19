"""How a process holds a model call's thread, chosen once as it starts: in the model call's Redis where it has one, by
its own lock where one process drives every thread, and elsewhere not at all: a call naming a thread is refused."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import wait_reached

import tai42_skeleton.routers.model_call as router
from tai42_skeleton.app.boot_rules import SERVE_WORKERS_VAR
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.errors import ThreadBusyError, ThreadNeedsRedisError
from tai42_skeleton.operations.model_call.thread_store import CallThread, delete_call_thread

from ..._fakes.scripted_chat import answer, call
from ..._http_requests import http_request
from ..._stopped_boot import boot_stopped_at
from ._rig import (
    DURABLE,
    HeldTool,
    Rig,
    RigStores,
    bind_rig_stores,
    on_the_platform,
    rig_bound,
    without_pause_index_redis,
)

_NEEDS_REDIS = (
    "thread t needs the model call's Redis on a deployment with more than one worker: set TAI_MODEL_CALL_REDIS_URL or "
    "TAI_DEFAULT_REDIS_URL"
)
_MANY_WRITERS = pytest.mark.parametrize(
    ("workers", "execution_backend"), [(2, False), (1, True)], ids=["two workers", "an execution backend"]
)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        without_pause_index_redis(monkeypatch)
        yield bound


@pytest.fixture
def unchosen(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Nothing chosen yet in this process; answers the choice on a deployment with no model-call Redis."""
    monkeypatch.setattr(thread_lease, "_choice", None)

    def _choose(workers: int, execution_backend: bool) -> None:
        thread_lease.choose_thread_drive_lease(
            redis_configured=False, workers=workers, execution_backend=execution_backend
        )

    return _choose


async def test_without_the_model_calls_redis_one_writer_serialises_two_calls_in_the_process(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    rig.tools.add(held.tool)
    thread: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE, "tools": ["slow"]}
    rig.script(call("slow"), answer("first answer"))
    first = asyncio.create_task(rig.call(input={"text": "first"}, **thread))
    await wait_reached(held.running, "the first call's tool")
    with monkeypatch.context() as patched:
        patched.setattr(thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=0))
        refused = rig.script()
        with pytest.raises(ThreadBusyError) as raised:
            await rig.call(input={"text": "refused"}, **thread)
    assert str(raised.value) == "thread t is still busy after 0 seconds: a call is still running on it"
    assert refused.sent == []

    rig.script(answer("second answer"))
    second = asyncio.create_task(rig.call(input={"text": "second"}, **thread))
    held.released.set()
    assert await first == "first answer"
    assert await second == "second answer"
    assert rig.lines() == [
        ("human", "first"),
        ("ai", ""),
        ("tool", "slow done"),
        ("ai", "first answer"),
        ("human", "second"),
        ("ai", "second answer"),
    ]
    assert await rig.redis.keys("*") == []


@_MANY_WRITERS
async def test_without_the_model_calls_redis_more_than_one_writer_refuses_a_thread(
    rig: Rig, unchosen: Callable[..., None], workers: int, execution_backend: bool
) -> None:
    unchosen(workers, execution_backend)
    model = rig.script()
    with pytest.raises(ThreadNeedsRedisError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE)
    assert (raised.value.status, str(raised.value)) == (501, _NEEDS_REDIS)
    assert model.sent == []
    assert all(not list(saver.list(None)) for saver in rig.savers.values())
    assert rig.active == []

    rig.script(answer("hello"))
    assert await rig.call(input={"text": "hi"}) == "hello"


async def test_where_no_call_drives_a_thread_its_stored_conversation_is_still_deleted(
    rig: Rig, unchosen: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    unchosen(1, False)
    rig.script(answer("hello"))
    await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE)
    monkeypatch.setattr(thread_lease, "_choice", None)
    unchosen(2, False)
    await delete_call_thread(CallThread(provider=DURABLE, stored_name="model-call:alice:t", given="t"))
    assert rig.lines() == []


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, unchosen: Callable[..., None]) -> AsyncIterator[Any]:
    """The platform's app on a deployment of two workers with no Redis for the model call."""
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    without_pause_index_redis(monkeypatch)
    monkeypatch.setattr(thread_lease, "_choice", None)
    unchosen(2, False)
    stores.script()
    async with on_the_platform(monkeypatch) as app:
        yield app


async def test_the_route_answers_the_501_of_a_thread_no_process_holds(platform: Any, door_context: Any) -> None:
    body = {"input": {"text": "hi"}, "thread": "t"}
    request = http_request(
        "POST", "/api/model-call", body=json.dumps(body).encode(), headers={"content-type": "application/json"}
    )
    response = await router.call_model(request)
    assert (response.status_code, json.loads(bytes(response.body))) == (501, {"error": _NEEDS_REDIS})


async def test_the_tool_face_answers_the_same_words(platform: Any, door_context: Any) -> None:
    with pytest.raises(ToolError) as raised:
        await platform.tools.run_tool("model_call", {"input": {"text": "hi"}, "thread": "t"})
    assert str(raised.value) == _NEEDS_REDIS


def test_the_lease_form_is_chosen_once(unchosen: Callable[..., None]) -> None:
    unchosen(1, False)
    chosen = thread_lease._choice
    unchosen(2, True)
    thread_lease.choose_thread_drive_lease(redis_configured=True, workers=2, execution_backend=True)
    assert thread_lease._choice is chosen


def test_a_process_that_chose_nothing_holds_no_thread(unchosen: Callable[..., None]) -> None:
    with pytest.raises(RuntimeError, match="is chosen as the process starts"):
        thread_lease._chosen()


@pytest.mark.parametrize(
    ("redis_url", "workers", "hold"),
    [
        ("redis://localhost:1/0", "2", thread_lease._held_in_redis),
        (None, "1", thread_lease._held_in_process),
        (None, "2", None),
    ],
    ids=["its Redis", "one worker", "two workers"],
)
async def test_the_boot_chooses_by_the_redis_and_the_worker_count(
    monkeypatch: pytest.MonkeyPatch, unchosen: Callable[..., None], redis_url: str | None, workers: str, hold: Any
) -> None:
    monkeypatch.setenv(SERVE_WORKERS_VAR, workers)
    if redis_url is not None:
        monkeypatch.setenv("TAI_MODEL_CALL_REDIS_URL", redis_url)
    reset_all_settings()
    await boot_stopped_at(monkeypatch, "start", Manifest())
    assert thread_lease._choice is not None
    assert thread_lease._choice.hold is hold
