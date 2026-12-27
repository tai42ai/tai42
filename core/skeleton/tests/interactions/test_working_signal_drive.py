"""What a continuation drive tells the working signal of the run it resumes.

A receiver-less drive of a run addressed to a participant holds the run's signal for its whole body and
first states the answer it resumes on, with the run's questions still open; a drive with a live
receiver states the answer only to a signal running for the receiver's run.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.conversations import channel_door
from tai42_contract.interactions import (
    NO_RUN_RESULT,
    DeliveryAddress,
    InteractionResponse,
    ResumeBuffered,
    reset_park_completion,
    set_park_completion,
)
from tai42_contract.states import StateContext

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.turn.completion_delivery import DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.interactions.store import InteractionStore

from .._interactions_store import configure_interactions_store
from ._continuation_support import async_req, make_wired, record_frame_binds

RUN_DELIVERY = "rd-ws"
THREAD = "bridge:line:+15550002222"
CLIENT = "+15550002222"
ADDRESS = DeliveryAddress(tool="probe_deliver", context={"route_name": "line", "client_address": CLIENT})
# A drive that left a sibling open: non-terminal, so nothing is delivered.
_BUFFERED = ResumeBuffered(remaining_ids=["q2"])


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    record_frame_binds(monkeypatch)
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


class _Signal:
    """Records the drive's calls on the working signal; ``loops`` are the run ids with a live loop."""

    def __init__(self, *loops: str) -> None:
        self.loops = set(loops)
        self.events: list[tuple[Any, ...]] = []

    @contextlib.contextmanager
    def hold(self, run_id: str, *, route_name: str, client_address: str):
        self.events.append(("hold", run_id, route_name, client_address))
        try:
            yield
        finally:
            self.events.append(("release", run_id))

    def has_loop(self, run_id: str | None) -> bool:
        return run_id in self.loops

    def resumed(self, run_id: str, interaction_id: str, *, pending) -> None:
        self.events.append(("resumed", run_id, interaction_id, list(pending)))


@pytest.fixture
def signal(monkeypatch) -> _Signal:
    fake = _Signal(run_completion_id(RUN_DELIVERY))
    monkeypatch.setattr(working_signal, "hold", fake.hold)
    monkeypatch.setattr(working_signal, "has_loop", fake.has_loop)
    monkeypatch.setattr(working_signal, "resumed", fake.resumed)
    return fake


def _continuation(signal: _Signal, outcome: Any = None, *, raises: Exception | None = None):
    async def _run(tool, interaction_id, answer, *args, **kwargs):
        signal.events.append(("drive", interaction_id))
        if raises is not None:
            raise raises
        return outcome

    return _run


def _ladder(signal: _Signal):
    async def _deliver(store, *, interaction_id, **kwargs):
        signal.events.append(("deliver", interaction_id))

    return _deliver


async def _park(wired, iid: str) -> None:
    request = async_req(wired.store, iid=iid).model_copy(update={"run_delivery_id": RUN_DELIVERY})
    await wired.store.add(wired.fake, request, idle_ttl=86400, run_delivery_id=RUN_DELIVERY)


async def _drive(
    wired,
    *,
    interaction_id: str = "q1",
    delivery: DeliveryAddress | None = ADDRESS,
    run_delivery_id: str | None = RUN_DELIVERY,
    receives_outcome: bool = False,
) -> Any:
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool="resume_tool",
        interaction_id=interaction_id,
        answer="yes",
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_context=StateContext(door=channel_door("line"), candidates=None, thread=THREAD),
        resumer_context=None,
        park_asked_by=("main",),
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=None,
        receives_outcome=receives_outcome,
    )


# --- the store reads the run's open questions -------------------------------------------------


async def test_the_runs_open_questions_are_its_pending_parks_but_the_named_one(wired):
    for iid in ("q1", "q2", "q3"):
        await _park(wired, iid)
    now = datetime.now(UTC)
    assert await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="q2", answer="y", answered_by="op", answered_at=now),
        "ag",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )

    assert await wired.store.run_members(wired.fake, RUN_DELIVERY) == ["q1", "q2", "q3"]
    assert await wired.store.pending_run_members(wired.fake, RUN_DELIVERY, excluding="q1") == ["q3"]
    assert await InteractionStore("other:").pending_run_members(wired.fake, RUN_DELIVERY, excluding="q1") == []


# --- a receiver-less drive holds the run's signal ----------------------------------------------


async def test_a_receiverless_drive_holds_the_signal_over_the_drive_and_the_delivery(wired, signal, monkeypatch):
    await _park(wired, "q1")
    await _park(wired, "q2")
    monkeypatch.setattr(continuation_module, "_run_continuation", _continuation(signal, {"ok": True}))
    monkeypatch.setattr(continuation_module, "_deliver_receiverless_outcome", _ladder(signal))

    assert await _drive(wired) is NO_RUN_RESULT

    run_id = run_completion_id(RUN_DELIVERY)
    assert signal.events == [
        ("hold", run_id, "line", CLIENT),
        ("resumed", run_id, "q1", ["q2"]),
        ("drive", "q1"),
        ("deliver", "q1"),
        ("release", run_id),
    ]


async def test_a_receiverless_drive_that_raises_releases_the_signal_and_keeps_its_due_record(
    wired, signal, monkeypatch
):
    await wired.fake.hset(
        wired.store.continuation_due_key("q1"),
        mapping={
            "tool": "resume_tool",
            "identity": "svc-key",
            "fingerprint": "fp-1",
            "answer": "null",
            "answered_by": "alice",
            "attempts": "0",
        },
    )
    monkeypatch.setattr(continuation_module, "_run_continuation", _continuation(signal, raises=RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        await _drive(wired)

    assert [e[0] for e in signal.events] == ["hold", "resumed", "drive", "release"]
    assert await wired.fake.hgetall(wired.store.continuation_due_key("q1")) != {}


@pytest.mark.parametrize(
    ("delivery", "run_delivery_id"),
    [(DeliveryAddress(tool="probe_deliver", context=None), RUN_DELIVERY), (ADDRESS, None)],
    ids=["no-participant", "no-run-delivery"],
)
async def test_a_drive_of_a_run_that_answers_no_participant_or_has_no_delivery_identity_holds_nothing(
    wired, signal, monkeypatch, delivery, run_delivery_id
):
    monkeypatch.setattr(continuation_module, "_run_continuation", _continuation(signal, _BUFFERED))
    await _drive(wired, delivery=delivery, run_delivery_id=run_delivery_id)
    assert [e[0] for e in signal.events if e[0] in ("hold", "release")] == []


async def test_a_failed_read_of_the_runs_open_questions_is_logged_and_the_drive_goes_on(
    wired, signal, monkeypatch, caplog
):
    async def _fails(r, run_delivery_id, *, excluding):
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(wired.store, "pending_run_members", _fails)
    monkeypatch.setattr(continuation_module, "_run_continuation", _continuation(signal, _BUFFERED))

    with caplog.at_level(logging.ERROR, logger=continuation_module.__name__):
        result = await _drive(wired)

    assert isinstance(result, ResumeBuffered)
    assert [e[0] for e in signal.events] == ["hold", "drive", "release"]
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


# --- a drive with a live receiver states the answer to the receiver's run ----------------------


@contextlib.contextmanager
def _turn(message_id: str):
    token = set_park_completion(DELIVER_TOOL_COMPLETION_NAME, {"message_id": message_id})
    try:
        yield
    finally:
        reset_park_completion(token)


async def test_a_receiver_drive_with_no_signal_for_its_run_reads_nothing(wired, signal, monkeypatch):
    reads: list[str] = []

    async def _spy(r, run_delivery_id, *, excluding):
        reads.append(excluding)
        return []

    monkeypatch.setattr(wired.store, "pending_run_members", _spy)
    monkeypatch.setattr(continuation_module, "_run_continuation", _continuation(signal, _BUFFERED))

    with _turn("turn-without-loop"):
        await _drive(wired, receives_outcome=True)

    assert reads == []
    assert [e[0] for e in signal.events] == ["drive"]


async def test_a_receiver_drive_states_the_answer_to_its_turns_signal(wired, signal, monkeypatch):
    await _park(wired, "q1")
    await _park(wired, "q2")
    signal.loops.add("turn-1")
    monkeypatch.setattr(continuation_module, "_run_continuation", _continuation(signal, _BUFFERED))

    with _turn("turn-1"):
        await _drive(wired, receives_outcome=True)

    assert signal.events == [("resumed", "turn-1", "q1", ["q2"]), ("drive", "q1")]
