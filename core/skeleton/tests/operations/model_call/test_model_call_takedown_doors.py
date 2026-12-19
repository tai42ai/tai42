"""A paused model call taken down on each kill door: its thread holds the question's withdrawn end, never a marker.

The platform's park store and its kill seam run as they are, over an in-process Redis, with the model call's own kill
handler registered for its resume tool; each door tears the run down through the one kill, and the model call's side
writes the end in the question's place and leaves no step of the thread standing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import (
    PARK_COMPLETION_WITHDRAWN,
    AnswerFormat,
    InteractionRequest,
    SuspendedInteraction,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import get_run_delivery_id, tool_call_frame
from tai42_kit.interactions import park_kill as kit_park_kill
from tai42_kit.interactions.park_kill import register_park_kill_handler
from tai42_kit.interactions.park_marker import read_suspended_interaction_marker

from tai42_skeleton.interactions import kill as kill_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.helper import cancel_parks_for_thread
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL, pause_thread_key, stored_thread_name
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume_tool import model_call_kill_handler

from ..._fakes.scripted_chat import call
from ..._interactions_store import configure_interactions_store
from ...interactions._continuation_support import make_wired
from ._rig import DURABLE, Rig, asking_tool, rig_bound

_QUESTION = "q1"
_THREAD_ID = "thread-q"
_PERSON = "p-q"


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    handlers: list[Any] = []
    monkeypatch.setattr(kit_park_kill, "_park_kill_handlers", handlers)
    register_park_kill_handler(model_call_kill_handler, continuation_tool=MODEL_CALL_RESUME_TOOL)
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


async def _paused_on_the_platform(rig: Rig, wired: SimpleNamespace, *, expired: bool = False) -> str:
    """A call on thread ``t`` paused on a question the platform's store holds; the run's delivery id."""
    rig.tools.add(asking_tool(_QUESTION))
    rig.script(call("ask", question="colour?"))
    with tool_call_frame():
        paused = await rig.call(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
        run_delivery_id = get_run_delivery_id()
    assert isinstance(paused, SuspendedInteraction)
    assert run_delivery_id is not None
    now = datetime.now(UTC)
    deadline = now - timedelta(seconds=1) if expired else now + timedelta(hours=1)
    request = InteractionRequest(
        interaction_id=_QUESTION,
        group_id="kg",
        question="colour?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key(_QUESTION),
        created_at=now,
        timeout_at=deadline,
        mode="async",
        continuation_tool=MODEL_CALL_RESUME_TOOL,
        continuation_identity="svc-key",
        continuation_state_context=StateContext(
            door="api:model-call",
            candidates=SubjectCandidates(target_kind="tool", target_name="model_call", by_kind={"person": _PERSON}),
            thread=None,
        ),
        expiry_at=deadline,
        on_expiry="kill",
        run_delivery_id=run_delivery_id,
    )
    await wired.store.add(
        wired.fake,
        request,
        idle_ttl=86400,
        continuation_fingerprint="fp-1",
        thread_id=_THREAD_ID,
        run_delivery_id=run_delivery_id,
    )
    return run_delivery_id


def _thread_ends(rig: Rig) -> list[Any]:
    saver = rig.savers[DURABLE]
    latest = saver.get_tuple({"configurable": {"thread_id": stored_thread_name("alice", "t")}})
    assert latest is not None
    return [m.content for m in latest.checkpoint["channel_values"]["messages"] if isinstance(m, ToolMessage)]


Door = Callable[[SimpleNamespace, str], Awaitable[Any]]


async def _cancel_door(wired: SimpleNamespace, _run: str) -> Any:
    return await kill_module.kill_park(
        wired.fake, wired.store, _QUESTION, "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN
    )


async def _thread_delete(_wired: SimpleNamespace, _run: str) -> Any:
    return await cancel_parks_for_thread(_THREAD_ID, reason="thread_deleted")


async def _subject_erase(_wired: SimpleNamespace, _run: str) -> Any:
    return await kill_module.kill_parks_for_subject("person", _PERSON, reason="person_erased")


async def _later_call(_wired: SimpleNamespace, run: str) -> Any:
    return await kill_module.kill_run_if_pending(run, reason="superseded", terminal=PARK_COMPLETION_WITHDRAWN)


async def _expiry(_wired: SimpleNamespace, _run: str) -> Any:
    return await reaper_module.reap_expired_parks_once()


@pytest.mark.parametrize(
    ("door", "reason", "expired"),
    [
        (_cancel_door, "cancelled", False),
        (_thread_delete, "thread_deleted", False),
        (_subject_erase, "person_erased", False),
        (_later_call, "superseded", False),
        (_expiry, "expired", True),
    ],
    ids=["cancel", "thread-delete", "subject-erase", "later-call", "expiry"],
)
async def test_a_take_down_on_each_door_leaves_the_withdrawn_end_and_no_marker(
    rig: Rig, wired: SimpleNamespace, door: Door, reason: str, expired: bool
) -> None:
    run = await _paused_on_the_platform(rig, wired, expired=expired)
    thread_key = pause_thread_key(DURABLE, stored_thread_name("alice", "t"))
    assert await pause_index().live_steps(thread_key) != []

    await door(wired, run)

    assert await pause_index().live_steps(thread_key) == []
    ends = _thread_ends(rig)
    assert ends == [f"withdrawn: {reason}"]
    assert all(read_suspended_interaction_marker(end) is None for end in ends)
    assert await wired.store.get_state(wired.fake, _QUESTION) is None
