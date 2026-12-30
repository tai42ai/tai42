"""The kill: the one seam every withdrawal door routes through, and it ends the whole run.

A kill revokes the named park and every other park of its run (prune, ticket, channel, kill-due)
before any driver is told, then kills each park through the driver holding it, and every run waiting
for it, and delivers the run's single terminal once through the platform ladder — durably, so whatever is not ready is
finished by the reaper and the door never fails once its own park is revoked. The four
conversation teardown doors (thread/person/route delete, person merge), the cancel doors and the
expiry reaper's ``on_expiry="kill"`` branch all reach it.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelSettlement, SendOutcome
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    AnswerFormat,
    ChainedResume,
    DeliveryAddress,
    InteractionRequest,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.interactions.park_drivers import ParkKillNotReadyError
from tai42_kit.interactions.park_index import DriveInProgressError, Waiter
from tests._fakes.addressing_channels import AddressingChannel

from tai42_skeleton.interactions import authorization, continuation_frame
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import kill as kill_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR
from tai42_skeleton.interactions.kill import kill_park
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.states.context import current_state_context

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.hooks_manager import RecordingHooksManager
from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_no_identity, drive_resumed_run, make_wired, record_frame_binds
from ._neutral_driver import NeutralDriver, neutral_driver, park_seams
from ._owed_record_time import age_owed_record, now_ms, use_one_minute_horizon


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    w = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    # The FAILED delivery fires the address by NAME through run_tool; point the resume-auth store
    # read at the same fake so a teardown handler's authorization check resolves against it.
    monkeypatch.setattr(authorization, "client_ctx", client_ctx_yielding(w.fake))
    monkeypatch.setattr(authorization, "interactions_settings", lambda: w.settings)
    monkeypatch.setattr(authorization, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(authorization, "InteractionStore", lambda _prefix: w.store)
    # An addressed run's terminal is delivered inside the ``continuation`` frame, which rebinds the
    # park's stored identity and fingerprint: record each rebinding instead of authenticating the key.
    w.bound_identities = record_frame_binds(monkeypatch)
    return w


@pytest.fixture
def kill_handlers(park_drivers_isolated) -> Iterator[dict[str, NeutralDriver]]:
    """The neutral drivers of the test, by the continuation tool each binds; each park added with one is held by it."""
    yield _drivers
    _drivers.clear()
    _owned.clear()


#: The neutral drivers of the running test, by continuation tool.
_drivers: dict[str, NeutralDriver] = {}


class _Tools:
    """A ``run_tool`` fake that dispatches by NAME and records the ambient delivery-fire context."""

    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.calls: list[dict[str, Any]] = []

    async def run_tool(self, key, arguments, *, offload_sync=False, continues_chain=None):
        from tai42_skeleton.runs.chokepoint import get_delivery_fire

        context = current_state_context()
        self.calls.append(
            {
                "key": key,
                "arguments": dict(arguments),
                "delivery_fire": get_delivery_fire(),
                "door": context.door if context is not None else None,
                "state_context": context,
            }
        )
        handler = self.handlers.get(key)
        return handler(arguments) if handler is not None else None


def _wire_tools(monkeypatch, handlers: dict[str, Any], channels: Any = None) -> _Tools:
    tools = _Tools(handlers)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tools, channels=channels, interactions=park_seams()))
    return tools


# The subjects of a park whose state context names only its turn.
_TURN_CANDIDATES = SubjectCandidates(target_kind="tool", target_name="resume_tool", by_kind={"person": "p1"})


async def _add_park(
    wired,
    *,
    iid: str,
    gid: str = "kg",
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None,
    candidates: SubjectCandidates | None = None,
    to: str = "user",
    thread_id: str | None = None,
    channel: str | None = None,
    recipient: str | None = None,
    sender_identity: str | None = None,
    chain_keys: list[str] | None = None,
    continuation_tool: str = "resume_tool",
    park_context: StateContext | None = None,
    turn_id: str | None = None,
) -> InteractionRequest:
    now = datetime.now(UTC)
    deadline = now + timedelta(hours=1)
    request = InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key(iid),
        created_at=now,
        timeout_at=deadline,
        mode="async",
        continuation_tool=continuation_tool,
        continuation_identity="svc-key",
        continuation_state_context=park_context
        or (
            StateContext(
                door="api:conversations-messages",
                candidates=candidates or _TURN_CANDIDATES,
                thread=None,
                turn_id=turn_id,
            )
            if candidates is not None or turn_id is not None
            else None
        ),
        expiry_at=deadline,
        run_delivery_id=run_delivery_id,
        delivery=delivery,
        channel=channel,
        recipient=recipient,
        sender_identity=sender_identity,
        chain_keys=chain_keys or [],
    )
    await wired.store.add(
        wired.fake,
        request,
        idle_ttl=86400,
        continuation_fingerprint="fp-1",
        thread_id=thread_id,
        to=to,  # type: ignore[arg-type]
        delivery=delivery,
        run_delivery_id=run_delivery_id,
    )
    if channel is not None:
        # The channel's delivery of the ask has ended.
        await wired.store.mark_delivery_over(wired.fake, iid, int(deadline.timestamp() * 1000))
    await _held(iid, continuation_tool, chain_keys or [], run_delivery_id)
    return request


def _withdrawn(request: InteractionRequest) -> ChannelSettlement:
    """The settle the channel that delivered ``request`` is handed when a kill withdraws it."""
    return ChannelSettlement(
        interaction_id=request.interaction_id,
        recipient=request.recipient,
        sender_identity=request.sender_identity,
        timeout_at=request.timeout_at,
        end="withdrawn",
    )


def _recording_handler(record: list[tuple[str, str]]):
    """A neutral driver that owns every key it is fired on and records each fire."""

    async def _handler(key: str, reason: str) -> bool:
        record.append((key, reason))
        return True

    return _handler


def _register(handler: Any, tool: str = "resume_tool") -> None:
    """Register a neutral driver binding the ``tool`` continuation that tells ``handler`` of each step it ends."""
    _drivers[tool] = neutral_driver(tool, namespace=f"neutral:{tool.replace('_', '-')}:park", on_end=handler)
    _owned[tool] = getattr(handler, "owned", None)


#: The keys each neutral driver of the running test holds, by continuation tool; ``None``: every key of its parks.
_owned: dict[str, set[str] | None] = {}


def _holder_of(key: str, continuation_tool: str) -> NeutralDriver | None:
    """The driver that holds ``key``: the one owning it by name, else the parks' own driver where it owns every key."""
    for tool, owned in _owned.items():
        if owned is not None and key in owned:
            return _drivers[tool]
    return _drivers.get(continuation_tool) if _owned.get(continuation_tool, set()) is None else None


async def _held(iid: str, continuation_tool: str, chain_keys: list[str], run_delivery_id: str | None) -> None:
    """Hold ``iid`` and each chain key, innermost first a run waiting for the step before it, on its holder.

    Every one is of the run ``run_delivery_id``.
    """
    keys = [iid, *reversed(chain_keys)]
    for waited_on, waiting in zip(keys, [*keys[1:], None], strict=True):
        driver = _holder_of(waited_on, continuation_tool)
        if driver is None:
            continue
        routing = None if waiting is None else ChainedResume("deliver_chained", waiting, ("a",))
        await driver.park(waited_on, waiter=None if routing is None else Waiter(routing, run_delivery_id))


async def _kill_due_present(wired, iid: str) -> bool:
    return bool(await wired.fake.hgetall(wired.store.kill_due_key(iid)))


async def _answered_park_with_expired_state(
    wired, *, iid: str, run_delivery_id: str, candidates: SubjectCandidates | None = None
) -> None:
    """An answered async park whose state hash has TTL-expired while its continuation-due record stands."""
    from tai42_contract.interactions import InteractionResponse

    now = datetime.now(UTC)
    await _add_park(
        wired,
        iid=iid,
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id=run_delivery_id,
        candidates=candidates,
    )
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id=iid, answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    # The state hash TTL-expires; the continuation-due record (and the subject index) still stand.
    await wired.fake.delete(wired.store.state_key(iid))
    assert bool(await wired.fake.hgetall(wired.store.continuation_due_key(iid)))


# --- the core kill: prune + handler + single FAILED --------------------------------------
# A park that captured a subject, a thread and an actor, and the context its terminal is delivered under.
_CAPTURED = StateContext(
    door="api:conversations-messages",
    candidates=SubjectCandidates(target_kind="agent", target_name="scope-k", by_kind={"person": "p-k"}),
    thread="thread-k",
    actor="alice",
)
_KILLED = _CAPTURED.model_copy(update={"door": CONTINUATION_DOOR.name})


def _deliveries(tools: _Tools) -> list[StateContext | None]:
    return [call["state_context"] for call in tools.calls if call["key"] == "deliver_tool"]


async def test_kill_prunes_fires_the_handler_and_delivers_the_door_failed(wired, monkeypatch, kill_handlers):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _add_park(
        wired,
        iid="k1",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-1",
    )

    result = await kill_park(wired.fake, wired.store, "k1", "kg", reason="cancelled")

    assert result == "pruned"
    # The driver teardown fired with the killed interaction + reason.
    assert record == [("k1", "cancelled")]
    # The run's single FAILED fired the door ONCE, inside the delivery-fire context, keyed by the run.
    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert len(fires) == 1
    assert fires[0]["arguments"]["status"] == PARK_COMPLETION_FAILED
    assert fires[0]["arguments"]["completion_id"] == run_completion_id("rd-1")
    assert fires[0]["delivery_fire"] == run_completion_id("rd-1")
    # The delivery runs as the park's run: its stored identity and fingerprint rebound, under the continuation door.
    assert fires[0]["door"] == CONTINUATION_DOOR.name
    assert wired.bound_identities == [("svc-key", "fp-1")]
    # State pruned, continuation-due cleared, kill-due cleared (teardown + delivery both committed).
    assert await wired.store.get_state(wired.fake, "k1") is None
    assert not await _kill_due_present(wired, "k1")


async def test_kill_entering_a_nested_caller_ask_fires_the_runs_own_door_once(wired, monkeypatch, kill_handlers):
    # A nested ``to="caller"`` ask stores the SAME run address + id as the route's ask, so a kill
    # entering at it reads the run's real address (not None) and fires the run's door FAILED once.
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(
        wired,
        iid="nested",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-9",
        to="caller",
    )
    await kill_park(wired.fake, wired.store, "nested", "kg", reason="cancelled")
    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert len(fires) == 1
    assert fires[0]["arguments"]["completion_id"] == run_completion_id("rd-9")


async def test_receiver_less_kill_subject_tracks_a_failed_outcome(wired, monkeypatch, kill_handlers):
    _wire_tools(monkeypatch, {})
    _register(_recording_handler([]))
    candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pX"})
    await _add_park(wired, iid="rl", delivery=None, run_delivery_id="rd-2", candidates=candidates)

    await kill_park(wired.fake, wired.store, "rl", "kg", reason="cancelled")

    # No address, but a subject: a ``failed`` waiting outcome keyed by the run's completion id.
    outcome = await wired.store.claim_outcome(wired.fake, run_completion_id("rd-2"))
    assert outcome is not None
    assert outcome.status == "failed"


async def test_a_receiver_less_kill_runs_as_the_parks_run(wired, monkeypatch, kill_handlers):
    _wire_tools(monkeypatch, {})
    _register(_recording_handler([]))
    ambient: list[StateContext | None] = []
    deliver_terminal = kill_module.deliver_terminal

    async def _recording_deliver_terminal(*args: Any, **kwargs: Any) -> None:
        ambient.append(current_state_context())
        await deliver_terminal(*args, **kwargs)

    monkeypatch.setattr(kill_module, "deliver_terminal", _recording_deliver_terminal)
    await _add_park(wired, iid="rn", delivery=None, run_delivery_id="rd-rn", park_context=_CAPTURED)

    await kill_park(wired.fake, wired.store, "rn", "kg", reason="cancelled")

    # The kill, the terminal's delivery in it, runs under the park's own identity at the ``continuation`` door.
    [context] = ambient
    assert context is not None
    assert context.door == CONTINUATION_DOOR.name
    assert wired.bound_identities == [("svc-key", "fp-1")]


async def test_kill_clears_a_buffered_siblings_due_record_even_when_answered(wired, monkeypatch, kill_handlers):
    # A buffered/answered sibling (a parallel branch) has a live continuation-due record; the
    # kill MULTI clears it UNCONDITIONALLY so nothing redelivers into the torn-down run.
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(
        wired,
        iid="sib",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-3",
    )
    # Drive it to answered, enqueuing its continuation-due record.
    from tai42_contract.interactions import InteractionResponse

    now = datetime.now(UTC)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="sib", answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    assert bool(await wired.fake.hgetall(wired.store.continuation_due_key("sib")))

    result = await kill_park(wired.fake, wired.store, "sib", "kg", reason="erased")

    assert result == "answered"
    # The sibling's continuation-due record + index member are gone; the reaper redelivers nothing.
    assert not bool(await wired.fake.hgetall(wired.store.continuation_due_key("sib")))
    assert await wired.store.due_continuations(wired.fake, now + timedelta(days=1)) == []


async def test_kill_of_an_answered_park_whose_state_aged_out_tears_down_now(wired, monkeypatch, kill_handlers):
    # A running entry whose state hash TTL-expired while its continuation-due record still stands: the
    # kill MULTI clears the entry, so the caller tears it down NOW instead of deferring to the reaper.
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _answered_park_with_expired_state(wired, iid="aged", run_delivery_id="rd-aged")

    result = await kill_park(wired.fake, wired.store, "aged", "kg", reason="cancelled")

    assert result == "pruned"
    # The teardown fired once and the run's single FAILED fired once, keyed by the run.
    assert record == [("aged", "cancelled")]
    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert len(fires) == 1
    assert fires[0]["arguments"]["status"] == PARK_COMPLETION_FAILED
    assert fires[0]["arguments"]["completion_id"] == run_completion_id("rd-aged")
    # The kill-due + continuation-due records are cleared, so the reaper redelivers nothing.
    assert not await _kill_due_present(wired, "aged")
    assert not bool(await wired.fake.hgetall(wired.store.continuation_due_key("aged")))


async def test_subject_erase_of_an_answered_park_whose_state_aged_out_counts_it_reached(
    wired, monkeypatch, kill_handlers
):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    candidates = SubjectCandidates(target_kind="agent", target_name="scope-k", by_kind={"person": "pK"})
    await _answered_park_with_expired_state(wired, iid="agedk", run_delivery_id="rd-agedk", candidates=candidates)

    reached = await kill_module.kill_parks_for_subject("person", "pK", reason="person_erased")

    # The aged-out running entry is torn down and REPORTED reached, not silently omitted as "gone".
    assert reached == ["agedk"]
    assert record == [("agedk", "person_erased")]
    assert not await _kill_due_present(wired, "agedk")


# --- durability: a transient teardown raise keeps the kill-due for the reaper -------------


async def test_a_transient_handler_raise_keeps_the_kill_due_and_the_reaper_redelivers(
    wired, monkeypatch, kill_handlers, caplog
):
    import logging

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    fail_first = {"count": 0}

    async def _handler(key: str, reason: str) -> bool:
        fail_first["count"] += 1
        if fail_first["count"] == 1:
            raise RuntimeError("ancestor not torn down yet")
        return True

    _register(_handler)
    await _add_park(
        wired,
        iid="tr",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-5",
    )

    # The door's promise holds (the park is revoked); the raise is logged at ERROR, the kill-due
    # record is KEPT and the FAILED is not fired.
    with caplog.at_level(logging.ERROR):
        assert await kill_park(wired.fake, wired.store, "tr", "kg", reason="cancelled") == "pruned"
    assert any("tr" in rec.getMessage() and rec.levelno == logging.ERROR for rec in caplog.records)
    assert await wired.store.get_state(wired.fake, "tr") is None
    assert await _kill_due_present(wired, "tr")
    assert not any(c["key"] == "deliver_tool" for c in tools.calls)

    # Advance the backoff window (the record is seeded one redelivery delay out): now it is due.
    await wired.fake.zadd(wired.store.kill_due_index_key, {"tr": 0})
    # The reaper's kill-due leg redelivers: the handler now returns, the FAILED fires, the record clears.
    redelivered = await reaper_module.redeliver_due_kills_once()
    assert redelivered == 1
    assert any(c["key"] == "deliver_tool" for c in tools.calls)
    assert not await _kill_due_present(wired, "tr")
    # The record the kill wrote off the state hash carries the park's identity and fingerprint; each attempt runs as it.
    assert wired.bound_identities == [("svc-key", "fp-1")] * 2


async def test_kill_first_retry_waits_the_redelivery_delay_not_the_reaper_interval(
    wired, monkeypatch, kill_handlers, caplog
):
    # A short reaper pass interval must not pull a kept kill-due record's first retry forward.
    import logging

    settings = wired.settings.model_copy(update={"expiry_reaper_interval_seconds": 0.01})
    monkeypatch.setattr(kill_module, "interactions_settings", lambda: settings)
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})

    async def _not_ready(key: str, reason: str) -> bool:
        raise RuntimeError("not torn down yet")

    _register(_not_ready)
    await _add_park(
        wired,
        iid="slow",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-slow",
    )

    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    with caplog.at_level(logging.ERROR):
        assert await kill_park(wired.fake, wired.store, "slow", "kg", reason="cancelled") == "pruned"
    after_ms = int(datetime.now(UTC).timestamp() * 1000)

    delay_ms = int(settings.redelivery_delay_seconds * 1000)
    first_retry_ms = await wired.fake.zscore(wired.store.kill_due_index_key, "slow")
    assert first_retry_ms is not None
    assert before_ms + delay_ms <= first_retry_ms <= after_ms + delay_ms


async def test_kill_due_redelivered_after_a_simulated_crash(wired, monkeypatch, kill_handlers):
    # A crash AFTER the teardown MULTI but BEFORE the FAILED delivery: the kill-due record stands
    # (seeded here as the MULTI would leave it), and the reaper redelivers the kill exactly once.
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await kill_handlers["resume_tool"].park("crash")
    # Seed a durable kill-due record + due index member (the shape ``enqueue_kill`` commits).
    await wired.fake.hset(
        wired.store.kill_due_key("crash"),
        mapping={
            "reason": "cancelled",
            "terminal": PARK_COMPLETION_FAILED,
            "attempts": "0",
            "deadline_ms": str(int(datetime.now(UTC).timestamp() * 1000) + 3_600_000),
            "delivery": DeliveryAddress(tool="deliver_tool", context=None).model_dump_json(),
            "run_delivery_id": "rd-6",
            "continuation_tool": "resume_tool",
            "identity": "svc-key",
            "fingerprint": "fp",
        },
    )
    await wired.fake.zadd(wired.store.kill_due_index_key, {"crash": 0})

    redelivered = await reaper_module.redeliver_due_kills_once()

    assert redelivered == 1
    assert record == [("crash", "cancelled")]
    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert len(fires) == 1
    assert fires[0]["arguments"]["completion_id"] == run_completion_id("rd-6")
    assert not await _kill_due_present(wired, "crash")


async def test_a_kill_redelivered_off_its_record_delivers_the_terminal_as_the_parks_run(
    wired, monkeypatch, kill_handlers
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await kill_handlers["resume_tool"].park("rk")
    await wired.fake.hset(
        wired.store.kill_due_key("rk"),
        mapping={
            "reason": "cancelled",
            "terminal": PARK_COMPLETION_FAILED,
            "attempts": "0",
            "deadline_ms": str(int(datetime.now(UTC).timestamp() * 1000) + 3_600_000),
            "delivery": _ADDRESS.model_dump_json(),
            "run_delivery_id": "rd-rk",
            "continuation_tool": "resume_tool",
            "identity": "svc-key",
            "fingerprint": "fp",
            "state_context": _CAPTURED.model_dump_json(),
        },
    )
    await wired.fake.zadd(wired.store.kill_due_index_key, {"rk": 0})

    assert await reaper_module.redeliver_due_kills_once() == 1

    assert _deliveries(tools) == [_KILLED]
    assert wired.bound_identities == [("svc-key", "fp")]


@pytest.fixture
def events(monkeypatch) -> RecordingHooksManager:
    from tai42_skeleton.hooks import cache as hooks_cache

    hooks = RecordingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: hooks)
    return hooks


async def _age_kill(wired, iid: str, seconds: float) -> None:
    """Let ``seconds`` pass for ``iid``'s kill-due record."""
    await age_owed_record(wired, wired.store.kill_due_key(iid), wired.store.kill_due_index_key, iid, seconds)


def _one_horizon_and_a_second(wired) -> int:
    """Seconds just past one horizon, the most a kill's deadline lies ahead."""
    return wired.settings.idle_ttl_seconds + 1


async def _past_its_deadline(wired, iid: str) -> None:
    """Put ``iid``'s kill-due record past its deadline and make it due now."""
    await wired.fake.hset(wired.store.kill_due_key(iid), "deadline_ms", str(now_ms() - 1000))
    await wired.fake.zadd(wired.store.kill_due_index_key, {iid: 0})


async def test_past_its_deadline_a_kill_closes_past_a_waiter_that_cannot_end_and_delivers_its_terminal(
    wired, monkeypatch, kill_handlers, events, caplog
):
    import logging

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    seen: list[str] = []
    attempts = {"n": 0}

    async def _handler(key: str, reason: str) -> bool:
        seen.append(key)
        if key == _K1:
            raise RuntimeError("the caller's driver cannot end its step")
        if key == "bd":
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("not yet")
        return True

    _register(_handler)
    await _add_park(wired, iid="bd", delivery=_ADDRESS, run_delivery_id="rd-bd", chain_keys=[_K2, _K1])
    with caplog.at_level(logging.ERROR):
        await kill_park(wired.fake, wired.store, "bd", "kg", reason="cancelled")
    assert seen == ["bd"]
    await _past_its_deadline(wired, "bd")
    seen.clear()

    with caplog.at_level(logging.ERROR):
        assert await reaper_module.redeliver_due_kills_once() == 1

    # The attempt ends bd, then K1, the run waiting for it, raises; the close at the bound finds bd ended and tries
    # K1 once more, which raises again: the close goes on without K2.
    assert seen == ["bd", _K1, _K1]
    assert any("bd" in rec.getMessage() and "the close goes on" in rec.getMessage() for rec in caplog.records)
    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.KILL_ABANDONED_EVENT_TOPIC, {"interaction_id": "bd", "run_delivery_id": "rd-bd"})
    ]
    assert not await _kill_due_present(wired, "bd")
    assert await wired.store.run_members(wired.fake, "rd-bd") == []
    assert await reaper_module.redeliver_due_kills_once() == 0
    assert len(events.events) == 1


def _live_drive_handler(holding: dict[str, bool], key: str):
    """A neutral driver whose step ``key`` a live drive holds while ``holding["on"]``."""

    async def _handler(fired: str, reason: str) -> bool:
        if fired == key and holding["on"]:
            raise DriveInProgressError("thread-1", fired)
        return True

    return _handler


async def test_a_kill_a_live_drive_turns_away_moves_its_deadline_and_never_reaches_the_bound(
    wired, monkeypatch, kill_handlers, events
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    holding = {"on": True}
    _register(_live_drive_handler(holding, "lv"))
    await _add_park(wired, iid="lv", delivery=_ADDRESS, run_delivery_id="rd-lv")
    await kill_park(wired.fake, wired.store, "lv", "kg", reason="cancelled")

    for _ in range(3):
        await _past_its_deadline(wired, "lv")
        before = now_ms()
        assert await reaper_module.redeliver_due_kills_once() == 1
        due = await wired.store.read_kill_due(wired.fake, "lv")
        assert due is not None
        assert due.deadline_ms >= before + wired.settings.idle_ttl_seconds * 1000

    assert _deliver_statuses(tools) == []
    assert events.events == []


async def test_a_kill_whose_driver_is_not_ready_moves_nothing_and_closes_at_the_bound(
    wired, monkeypatch, kill_handlers, events
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_owning_handler(set(), [], not_ready={"nr2"}))
    await _add_park(wired, iid="nr2", delivery=_ADDRESS, run_delivery_id="rd-nr2")
    await kill_park(wired.fake, wired.store, "nr2", "kg", reason="cancelled")
    deadline = (await wired.store.read_kill_due(wired.fake, "nr2")).deadline_ms

    await wired.fake.zadd(wired.store.kill_due_index_key, {"nr2": 0})
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert (await wired.store.read_kill_due(wired.fake, "nr2")).deadline_ms == deadline

    await _past_its_deadline(wired, "nr2")
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert [e.topic for e in events.events] == [reaper_module.KILL_ABANDONED_EVENT_TOPIC]
    assert not await _kill_due_present(wired, "nr2")


async def test_an_attempt_just_before_a_moved_deadline_never_schedules_the_kill_past_its_bound(
    wired, monkeypatch, kill_handlers, events
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    holding = {"on": True}

    async def _handler(key: str, reason: str) -> bool:
        if holding["on"]:
            raise DriveInProgressError("thread-1", key)
        raise ParkKillNotReadyError(key, "a nested link still pending")

    _register(_handler)
    await _add_park(wired, iid="gap", delivery=_ADDRESS, run_delivery_id="rd-gap")
    await kill_park(wired.fake, wired.store, "gap", "kg", reason="cancelled")
    key = wired.store.kill_due_key("gap")
    # Enough attempts made that the backoff sits at its cap, one horizon.
    await wired.fake.hset(key, "attempts", "20")
    await _past_its_deadline(wired, "gap")
    assert await reaper_module.redeliver_due_kills_once() == 1

    # The drive has ended but a link is not ready. A pass lands a minute before the moved deadline,
    # less than the capped backoff, the record's TTL ending one horizon past that deadline, as the move set it.
    holding["on"] = False
    before_deadline_s = 60
    await wired.fake.hset(key, "deadline_ms", str(now_ms() + before_deadline_s * 1000))
    await wired.fake.expire(key, wired.settings.idle_ttl_seconds + before_deadline_s)
    await wired.fake.zadd(wired.store.kill_due_index_key, {"gap": 0})
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert _deliver_statuses(tools) == []

    # The kill's next attempt is due at its deadline, so the pass past it closes the kill at its bound.
    await _age_kill(wired, "gap", before_deadline_s + 1)
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.KILL_ABANDONED_EVENT_TOPIC, {"interaction_id": "gap", "run_delivery_id": "rd-gap"})
    ]
    assert not await _kill_due_present(wired, "gap")


def _deliver_raising_once(monkeypatch, before_raise=None) -> None:
    """The kill's terminal delivery raises once (after ``before_raise``, where given), then delivers."""
    deliver_terminal = kill_module.deliver_terminal
    raised = {"once": False}

    async def _deliver(*args: Any, **kwargs: Any) -> None:
        if not raised["once"]:
            raised["once"] = True
            if before_raise is not None:
                await before_raise()
            raise RuntimeError("the store is unreachable")
        await deliver_terminal(*args, **kwargs)

    monkeypatch.setattr(kill_module, "deliver_terminal", _deliver)


async def test_a_kill_dead_letter_raising_at_its_delivery_after_a_deadline_move_is_repeated_at_the_next_pass(
    wired, monkeypatch, kill_handlers, events, caplog
):
    import logging

    use_one_minute_horizon(monkeypatch, wired)
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    holding = {"on": True}

    async def _handler(key: str, reason: str) -> bool:
        if holding["on"]:
            raise DriveInProgressError("thread-1", key)
        raise ParkKillNotReadyError(key, "a nested link still pending")

    _register(_handler)
    _deliver_raising_once(monkeypatch)
    await _add_park(wired, iid="dl", delivery=_ADDRESS, run_delivery_id="rd-dl")
    caplog.set_level(logging.ERROR)
    await kill_park(wired.fake, wired.store, "dl", "kg", reason="cancelled")

    # Past the first deadline a live drive turns the attempt away: the deadline moves one horizon on.
    await _age_kill(wired, "dl", _one_horizon_and_a_second(wired))
    first_deadline = (await wired.store.read_kill_due(wired.fake, "dl")).deadline_ms
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert (await wired.store.read_kill_due(wired.fake, "dl")).deadline_ms > first_deadline

    # Past the moved deadline the dead letter runs and its delivery raises: the record stands.
    holding["on"] = False
    await _age_kill(wired, "dl", _one_horizon_and_a_second(wired))
    assert await reaper_module.redeliver_due_kills_once() == 0
    assert _deliver_statuses(tools) == []
    assert await _kill_due_present(wired, "dl")

    # The next pass repeats the dead letter and delivers the terminal.
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.KILL_ABANDONED_EVENT_TOPIC, {"interaction_id": "dl", "run_delivery_id": "rd-dl"})
    ]
    assert not await _kill_due_present(wired, "dl")

    await _age_kill(wired, "dl", _one_horizon_and_a_second(wired))
    assert await reaper_module.redeliver_due_kills_once() == 0
    assert not any("aged out" in r.getMessage() for r in caplog.records)
    assert len(events.events) == 1


async def test_a_kill_dead_letter_raising_after_its_record_was_cleared_adds_no_index_member(
    wired, monkeypatch, kill_handlers, events
):
    use_one_minute_horizon(monkeypatch, wired)
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_owning_handler(set(), [], not_ready={"cl"}))

    async def _cleared_meanwhile() -> None:
        await wired.store.clear_kill_due(wired.fake, "cl")

    _deliver_raising_once(monkeypatch, before_raise=_cleared_meanwhile)
    await _add_park(wired, iid="cl", delivery=_ADDRESS, run_delivery_id="rd-cl")
    await kill_park(wired.fake, wired.store, "cl", "kg", reason="cancelled")

    await _age_kill(wired, "cl", _one_horizon_and_a_second(wired))
    assert await reaper_module.redeliver_due_kills_once() == 0

    assert await wired.fake.zscore(wired.store.kill_due_index_key, "cl") is None
    assert not await _kill_due_present(wired, "cl")
    assert events.events == []


async def test_a_second_revoke_of_a_park_whose_kill_is_owed_writes_nothing(wired, monkeypatch, kill_handlers):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_owning_handler(set(), [], not_ready={"rv"}))
    from tai42_contract.interactions import InteractionResponse

    await _add_park(wired, iid="rv", delivery=_ADDRESS, run_delivery_id="rd-rv")
    now = datetime.now(UTC)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="rv", answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    await kill_park(wired.fake, wired.store, "rv", "kg", reason="cancelled")
    # The answered park's state stands, so a second revoke reaches the store's kill write.
    assert await wired.store.get_state(wired.fake, "rv") is not None
    first = await wired.fake.hgetall(wired.store.kill_due_key("rv"))
    await wired.fake.hset(wired.store.kill_due_key("rv"), "attempts", "2")

    assert await kill_park(wired.fake, wired.store, "rv", "kg", reason="cancelled") == "gone"

    second = await wired.fake.hgetall(wired.store.kill_due_key("rv"))
    assert second["deadline_ms"] == first["deadline_ms"]
    assert second["attempts"] == "2"


async def test_two_answered_parks_of_one_run_close_at_the_bound_with_the_index_empty(
    wired, monkeypatch, kill_handlers, events
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_owning_handler(set(), [], not_ready={"a1", "a2"}))
    await _answered_park_with_expired_state(wired, iid="a1", run_delivery_id="rd-aa")
    await _answered_park_with_expired_state(wired, iid="a2", run_delivery_id="rd-aa")
    await kill_park(wired.fake, wired.store, "a1", "kg", reason="cancelled")
    assert sorted(await wired.store.run_members(wired.fake, "rd-aa")) == ["a1", "a2"]

    await _past_its_deadline(wired, "a1")
    await _past_its_deadline(wired, "a2")
    assert await reaper_module.redeliver_due_kills_once() == 2

    assert await wired.store.run_members(wired.fake, "rd-aa") == []
    assert not await _kill_due_present(wired, "a1")
    assert not await _kill_due_present(wired, "a2")
    # Each close delivers the run's one terminal, keyed by the run's completion id, so it lands once.
    fires = [c["arguments"] for c in tools.calls if c["key"] == "deliver_tool"]
    assert {(f["status"], f["completion_id"]) for f in fires} == {(PARK_COMPLETION_FAILED, run_completion_id("rd-aa"))}
    assert sorted(e.payload["interaction_id"] for e in events.events) == ["a1", "a2"]


async def test_an_attempt_failing_before_any_handler_on_every_pass_closes_at_the_bound(
    wired, monkeypatch, kill_handlers, events
):
    from tai42_skeleton.interactions import park_turn_writes

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    seen: list[str] = []
    _register(_owning_handler({"fb", _K1}, seen))

    async def _finish(turn_id: str) -> int:
        raise ConnectionError("states store down")

    monkeypatch.setattr(park_turn_writes, "finish_outcome_writes_unmade", _finish)
    await _add_park(wired, iid="fb", delivery=_ADDRESS, run_delivery_id="rd-fb", turn_id="t-9", chain_keys=[_K1])
    await kill_park(wired.fake, wired.store, "fb", "kg", reason="cancelled")
    await wired.fake.zadd(wired.store.kill_due_index_key, {"fb": 0})
    assert await reaper_module.redeliver_due_kills_once() == 1
    assert seen == []
    assert await _kill_due_present(wired, "fb")

    await _past_its_deadline(wired, "fb")
    assert await reaper_module.redeliver_due_kills_once() == 1

    assert seen == ["fb", _K1]
    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert not await _kill_due_present(wired, "fb")
    assert await wired.store.run_members(wired.fake, "rd-fb") == []


async def test_a_kill_held_off_by_a_live_drive_keeps_its_run_refused_until_the_drive_ends_and_completes_it(
    wired, monkeypatch, kill_handlers, events
):
    from tai42_contract.interactions import ParkRunTakenDownError, SuspendedInteraction
    from tai42_contract.tools import RunDelivery, run_delivery

    from tai42_skeleton.runs.chokepoint import resume_origin

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    holding = {"on": True}
    _register(_live_drive_handler(holding, "hd"))
    await _answered_park_with_expired_state(wired, iid="hd", run_delivery_id="rd-hd")
    await kill_park(wired.fake, wired.store, "hd", "kg", reason="cancelled")
    mark = wired.store.run_killed_key("rd-hd")
    record = wired.store.kill_due_key("hd")

    for _ in range(3):
        # Time passes: the mark and the record near their ends while the drive holds the step.
        await wired.fake.expire(mark, 5)
        await wired.fake.expire(record, 5)
        await _past_its_deadline(wired, "hd")
        assert await reaper_module.redeliver_due_kills_once() == 1
        assert await wired.fake.ttl(record) > 5
        assert await wired.fake.ttl(mark) >= await wired.fake.ttl(record)

    with resume_origin("hd"), run_delivery(RunDelivery("rd-hd", _ADDRESS)), pytest.raises(ParkRunTakenDownError):
        await authorization.assert_resume_authorized("hd")
    with pytest.raises(ParkRunTakenDownError):
        await _add_park(wired, iid="new", delivery=_ADDRESS, run_delivery_id="rd-hd")
    assert await wired.store.get_state(wired.fake, "new") is None
    assert _deliver_statuses(tools) == []

    async def _drive_ends(*_args: Any, **_kwargs: Any) -> Any:
        holding["on"] = False
        return SuspendedInteraction(interaction_id="hd")

    monkeypatch.setattr(continuation_module, "_run_continuation", _drive_ends)
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    await drive_resumed_run(
        wired, tool="resume_tool", interaction_id="hd", delivery=_ADDRESS, run_delivery_id="rd-hd", ticket=False
    )

    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert not await _kill_due_present(wired, "hd")
    assert await wired.store.run_members(wired.fake, "rd-hd") == []
    assert events.events == []


# --- expiry: kill vs resume --------------------------------------------------------------


async def test_expiry_kill_tears_the_run_down_and_fires_the_door_failed(wired, monkeypatch, kill_handlers):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await kill_handlers["resume_tool"].park("ek")
    past = datetime.now(UTC) - timedelta(seconds=1)
    request = InteractionRequest(
        interaction_id="ek",
        group_id="eg",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("ek"),
        created_at=datetime.now(UTC),
        timeout_at=past,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=past,
        on_expiry="kill",
        run_delivery_id="rd-8",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
    )
    await wired.store.add(
        wired.fake,
        request,
        idle_ttl=86400,
        continuation_fingerprint="fp-1",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-8",
    )

    assert await reaper_module.reap_expired_parks_once() == 1
    # The whole run was taken down and the run's door FAILED delivered.
    assert record == [("ek", "expired")]
    assert any(c["key"] == "deliver_tool" and c["arguments"]["status"] == PARK_COMPLETION_FAILED for c in tools.calls)
    assert await wired.store.get_state(wired.fake, "ek") is None


async def test_expiry_kill_skips_a_park_answered_in_the_claim_window(wired, monkeypatch, kill_handlers):
    # An answer that commits between the reaper's read and its atomic claim: the single-park
    # pending-gate (``KILL_ACT_ON_PENDING``) sees the park answered and does NOTHING — no teardown,
    # no FAILED, no due-record deletion — so the answer's own continuation owns the run.
    from tai42_contract.interactions import InteractionResponse

    from tai42_skeleton.interactions.store import KILL_ACT_ON_PENDING

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _add_park(
        wired,
        iid="race",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-race",
    )
    # The answer lands (the run is now resuming, its continuation-due record enqueued).
    now = datetime.now(UTC)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="race", answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )

    # The expiry door's kill, on the single-park precondition, claims only a pending park.
    result = await kill_park(wired.fake, wired.store, "race", "kg", reason="expired", act_on=KILL_ACT_ON_PENDING)

    assert result == "answered"
    # No teardown fired, no FAILED delivered, and the answer's continuation-due record is intact.
    assert record == []
    assert not any(c["key"] == "deliver_tool" for c in tools.calls)
    assert bool(await wired.fake.hgetall(wired.store.continuation_due_key("race")))
    assert not await _kill_due_present(wired, "race")


async def test_expiry_resume_takes_the_continuation_path_not_the_kill(wired, monkeypatch, kill_handlers):
    # ``on_expiry="resume"`` fires the stored continuation (the resume path), never the kill.
    killed: list[tuple[str, str]] = []
    _register(_recording_handler(killed))
    captured: list[str] = []

    async def _stub(
        tool,
        interaction_id,
        answer,
        park_asked_by=(),
        *,
        answered_by,
        reply_to_medium_message_id,
        params,
    ):
        captured.append(interaction_id)
        from tai42_contract.interactions import SuspendedInteraction

        return SuspendedInteraction(interaction_id=interaction_id)

    monkeypatch.setattr(continuation_module, "_run_continuation", _stub)
    past = datetime.now(UTC) - timedelta(seconds=1)
    request = InteractionRequest(
        interaction_id="er",
        group_id="eg",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("er"),
        created_at=datetime.now(UTC),
        timeout_at=past,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=past,
        on_expiry="resume",
        run_delivery_id="rd-r",
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp-1", run_delivery_id="rd-r")

    assert await reaper_module.reap_expired_parks_once() == 1
    import asyncio

    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert captured == ["er"]  # the continuation fired
    assert killed == []  # nothing was killed


# --- the waiting-outcome retention sweep -------------------------------------------------


async def test_retention_sweep_drops_an_aged_untaken_outcome_once(wired, monkeypatch, kill_handlers, caplog):
    import logging

    from tai42_skeleton.hooks import cache as hooks_cache

    hooks = RecordingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: hooks)
    caplog.set_level(logging.ERROR)
    cands = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pS"})
    await wired.store.add_outcome(
        wired.fake,
        completion_id="cid-s",
        interaction_id="iid-s",
        status="finished",
        result={"v": 1},
        candidates=cands,
        retention_ttl=2 * wired.settings.idle_ttl_seconds,
        run_delivery_id="rd-s",
    )
    # Age its retention-index member past the horizon so the sweep sees it due.
    await wired.fake.zadd(wired.store.outcome_retention_index_key, {"cid-s": 0})

    assert await reaper_module.sweep_untaken_outcomes_once() == 1

    # Emitted ONCE naming the run, logged at error, and the outcome row is gone.
    assert len(hooks.events) == 1
    assert hooks.events[0].topic == reaper_module.OUTCOME_DROPPED_UNTAKEN_EVENT_TOPIC
    assert hooks.events[0].payload == {
        "completion_id": "cid-s",
        "interaction_id": "iid-s",
        "run_delivery_id": "rd-s",
        "subjects": {"target_kind": "agent", "target_name": "a", "by_kind": {"person": "pS"}},
    }
    assert any("dropped untaken" in rec.message for rec in caplog.records)
    assert await wired.store.claim_outcome(wired.fake, "cid-s") is None
    # A second pass finds nothing and emits nothing.
    assert await reaper_module.sweep_untaken_outcomes_once() == 0
    assert len(hooks.events) == 1


async def test_retention_sweep_never_emits_for_a_taken_outcome(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.hooks import cache as hooks_cache

    hooks = RecordingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: hooks)
    cands = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pT"})
    await wired.store.add_outcome(
        wired.fake,
        completion_id="cid-t",
        interaction_id="iid-t",
        status="finished",
        result=1,
        candidates=cands,
        retention_ttl=3600,
        run_delivery_id="rd-t",
    )
    # The subject owner takes it, dropping its retention-index member in the SAME atomic step.
    assert await wired.store.claim_outcome(wired.fake, "cid-t") is not None
    # The sweep no longer lists it (the take removed the member), so it drops nothing and emits nothing.
    assert await reaper_module.sweep_untaken_outcomes_once() == 0
    assert hooks.events == []


async def test_retention_sweep_reconciles_an_index_member_whose_row_is_gone(wired, monkeypatch, kill_handlers, caplog):
    import logging

    from tai42_skeleton.hooks import cache as hooks_cache

    hooks = RecordingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: hooks)
    caplog.set_level(logging.ERROR)
    cands = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pO"})
    await wired.store.add_outcome(
        wired.fake,
        completion_id="cid-o",
        interaction_id="iid-o",
        status="finished",
        result={"v": 1},
        candidates=cands,
        retention_ttl=2 * wired.settings.idle_ttl_seconds,
        run_delivery_id="rd-o",
    )
    # The Redis TTL backstop deleted the row, but the no-TTL retention member lingers (aged past the
    # horizon): the exact orphan the sweep must reconcile rather than re-read every pass.
    await wired.fake.delete(wired.store.outcome_key("cid-o"))
    await wired.fake.zadd(wired.store.outcome_retention_index_key, {"cid-o": 0})

    assert await reaper_module.sweep_untaken_outcomes_once() == 1

    # The silent loss is still reported ONCE, logged at error, carrying only the completion id the
    # member holds (interaction/run ids unavailable — the row is gone — so null).
    assert len(hooks.events) == 1
    assert hooks.events[0].topic == reaper_module.OUTCOME_DROPPED_UNTAKEN_EVENT_TOPIC
    assert hooks.events[0].payload == {
        "completion_id": "cid-o",
        "interaction_id": None,
        "run_delivery_id": None,
        "subjects": None,
    }
    assert any("TTL backstop" in rec.message for rec in caplog.records)
    # The orphaned index members are gone from both zsets, so a second pass is a no-op.
    assert await wired.fake.zrangebyscore(wired.store.outcome_retention_index_key, 0, 2**63) == []
    assert await wired.fake.zrangebyscore(wired.store.open_caller_key, 0, 2**63) == []
    assert await reaper_module.sweep_untaken_outcomes_once() == 0
    assert len(hooks.events) == 1


# --- the erase / merge doors reach the kill seam -----------------------------------------


async def test_erase_by_subject_key_reaches_a_park_on_another_thread(wired, monkeypatch, kill_handlers):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    # A park addressed to person ``pE`` under a scope, reachable only through the subject index.
    candidates = SubjectCandidates(target_kind="agent", target_name="scope-x", by_kind={"person": "pE"})
    await _add_park(
        wired,
        iid="erased",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-e",
        candidates=candidates,
    )

    reached = await kill_module.kill_parks_for_subject("person", "pE", reason="person_erased")

    assert reached == ["erased"]
    assert record == [("erased", "person_erased")]
    assert await wired.store.get_state(wired.fake, "erased") is None


async def test_merge_rekeys_the_index_stored_context_and_thread_index(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.helper import rekey_park_subjects

    candidates = SubjectCandidates(
        target_kind="agent",
        target_name="scope-m",
        by_kind={"person": "absorbed", "thread": "bridge:@person:absorbed"},
    )
    await _add_park(wired, iid="m1", delivery=None, run_delivery_id="rd-m", candidates=candidates)

    await rekey_park_subjects(
        [("person", "absorbed", "survivor"), ("thread", "bridge:@person:absorbed", "bridge:@person:survivor")]
    )

    # The subject index moved from the absorbed person key to the survivor's.
    assert await wired.fake.smembers(wired.store.subject_parks_key("agent", "scope-m", "person", "absorbed")) == set()
    assert await wired.fake.smembers(wired.store.subject_parks_key("agent", "scope-m", "person", "survivor")) == {"m1"}
    # The person-thread key was re-keyed too.
    assert await wired.fake.smembers(
        wired.store.subject_parks_key("agent", "scope-m", "thread", "bridge:@person:survivor")
    ) == {"m1"}
    # The stored subject descriptor now names the survivor.
    import json

    from tai42_skeleton.interactions.store import serde

    raw = await wired.fake.hgetall(wired.store.state_key("m1"))
    descriptor = json.loads(serde.as_str(raw[b"subjects"] if b"subjects" in raw else raw["subjects"]))
    assert descriptor["by_kind"]["person"] == "survivor"
    assert descriptor["by_kind"]["thread"] == "bridge:@person:survivor"


# --- every teardown door routes through the kill seam ------------------------------------


async def test_cancel_door_routes_to_kill_park(wired, monkeypatch):
    from tai42_skeleton.operations import interactions as ops

    monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(ops, "interactions_settings", lambda: wired.settings)
    calls: list[str] = []

    async def _spy(r, store, interaction_id, group_id, *, reason, act_on=None, terminal=None):
        calls.append(interaction_id)
        return "pruned"

    monkeypatch.setattr(ops, "kill_park", _spy)
    await _add_park(wired, iid="cd", delivery=None, run_delivery_id="rd-cd")
    with bound_caller_identity("answerer-x", is_admin=True):
        await ops.cancel_interaction("cd")
    assert calls == ["cd"]


async def test_the_cancel_door_delivers_an_addressed_runs_terminal_as_the_parks_run(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.operations import interactions as ops

    monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(ops, "interactions_settings", lambda: wired.settings)
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="cc", delivery=_ADDRESS, run_delivery_id="rd-cc", park_context=_CAPTURED)

    with bound_caller_identity("answerer-x", is_admin=True):
        await ops.cancel_interaction("cc")

    assert _deliveries(tools) == [_KILLED]
    assert wired.bound_identities == [("svc-key", "fp-1")]


async def test_a_thread_delete_delivers_an_addressed_runs_terminal_as_the_parks_run(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="td", delivery=_ADDRESS, run_delivery_id="rd-td", park_context=_CAPTURED)

    assert await cancel_parks_for_thread("thread-k", reason="thread_deleted") == ["td"]

    assert _deliveries(tools) == [_KILLED]
    assert wired.bound_identities == [("svc-key", "fp-1")]


async def test_cancel_parks_for_thread_kills_via_both_indices(wired, monkeypatch, kill_handlers):
    # The thread/route-delete seam reaches a thread-bound park (thread reverse index) AND a
    # conversation park (subject index for kind="thread"), routing each through the kill seam.
    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    # A background park bound to the thread (reverse index only, no subject context).
    await _add_park(
        wired,
        iid="bg",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-bg",
        thread_id="bridge:chat:z",
    )
    # A conversation park addressed to the thread subject.
    candidates = SubjectCandidates(target_kind="agent", target_name="scope-z", by_kind={"thread": "bridge:chat:z"})
    await _add_park(
        wired,
        iid="conv",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-conv",
        candidates=candidates,
    )

    reached = await cancel_parks_for_thread("bridge:chat:z", reason="route_deleted")

    assert set(reached) == {"bg", "conv"}
    assert {iid for iid, _r in record} == {"bg", "conv"}
    assert await wired.store.get_state(wired.fake, "bg") is None
    assert await wired.store.get_state(wired.fake, "conv") is None


async def test_a_thread_forget_withdraws_a_park_answered_by_a_quoting_reply_before_its_continuation_runs(
    wired, monkeypatch, kill_handlers
):
    # The quoting reply is claimed (its continuation-due record holds the quoted message's id) and the
    # thread is forgotten before the continuation drives: the park is withdrawn, so no continuation
    # ever runs with a quote of the forgotten thread.
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN, InteractionResponse

    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    ran: list[str] = []

    async def _never(*args, **kwargs):
        ran.append("continuation")

    monkeypatch.setattr(continuation_module, "_run_continuation", _never)
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    candidates = SubjectCandidates(target_kind="agent", target_name="scope-q", by_kind={"thread": "bridge:chat:q"})
    await _add_park(
        wired,
        iid="quoted",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-quoted",
        candidates=candidates,
    )
    now = datetime.now(UTC)
    response = InteractionResponse(
        interaction_id="quoted",
        answer="yes",
        answered_by="participant",
        answered_at=now,
        medium_message_id="mid-reply",
        reply_to_medium_message_id="mid-quoted",
    )
    assert await wired.store.record_answer(
        wired.fake,
        response,
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    due = await wired.fake.hgetall(wired.store.continuation_due_key("quoted"))
    assert "mid-quoted" in str(due)

    reached = await cancel_parks_for_thread("bridge:chat:q", reason="thread_deleted")

    assert reached == ["quoted"]
    assert not bool(await wired.fake.hgetall(wired.store.continuation_due_key("quoted")))
    assert await wired.store.due_continuations(wired.fake, now + timedelta(days=1)) == []
    assert ran == []
    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert [f["arguments"]["status"] for f in fires] == [PARK_COMPLETION_WITHDRAWN]


async def test_cancel_parks_for_thread_also_reaches_the_extra_subjects(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    # One park reachable only through the person subject, one only through the aggregated thread.
    person_c = SubjectCandidates(target_kind="agent", target_name="s", by_kind={"person": "pP"})
    thread_c = SubjectCandidates(target_kind="agent", target_name="s", by_kind={"thread": "bridge:@person:pP"})
    await _add_park(wired, iid="byperson", delivery=None, run_delivery_id="rd-p1", candidates=person_c)
    await _add_park(wired, iid="bythread", delivery=None, run_delivery_id="rd-p2", candidates=thread_c)

    reached = await cancel_parks_for_thread(
        "bridge:@person:pP", also_subjects=[("person", "pP")], reason="person_erased"
    )

    assert set(reached) == {"byperson", "bythread"}
    assert await wired.store.get_state(wired.fake, "byperson") is None
    assert await wired.store.get_state(wired.fake, "bythread") is None


async def test_cancel_parks_for_thread_leaves_the_parks_its_filter_does_not_name(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    thread = "bridge:chat:f"
    candidates = SubjectCandidates(target_kind="agent", target_name="scope-f", by_kind={"thread": thread})
    here, there = (DeliveryAddress(tool="deliver_tool", context={"place": place}) for place in ("here", "there"))
    await _add_park(wired, iid="bound", delivery=here, run_delivery_id="rd-1", thread_id=thread)
    await _add_park(wired, iid="about", delivery=here, run_delivery_id="rd-2", candidates=candidates)
    await _add_park(wired, iid="kept", delivery=there, run_delivery_id="rd-3", thread_id=thread)
    await _add_park(wired, iid="unaddressed", delivery=None, run_delivery_id="rd-4", thread_id=thread)
    await wired.fake.sadd(wired.store.thread_parks_key(thread), "vanished")

    reached = await cancel_parks_for_thread(thread, addressed=lambda address: address == here, reason="route_deleted")

    assert set(reached) == {"bound", "about"}
    assert await wired.store.get_state(wired.fake, "bound") is None
    assert await wired.store.get_state(wired.fake, "about") is None
    # Each park left stands in the thread's index, so a later delete still reaches it; an orphan entry goes.
    assert set(await wired.store.thread_park_members(wired.fake, thread)) == {"kept", "unaddressed"}
    assert set(await cancel_parks_for_thread(thread, reason="thread_deleted")) == {"kept", "unaddressed"}


async def test_rekey_park_subjects_skips_a_move_onto_itself(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.helper import rekey_park_subjects

    candidates = SubjectCandidates(target_kind="agent", target_name="scope-s", by_kind={"person": "same"})
    await _add_park(wired, iid="s1", delivery=None, run_delivery_id="rd-s", candidates=candidates)
    await rekey_park_subjects([("person", "same", "same")])
    assert await wired.fake.smembers(wired.store.subject_parks_key("agent", "scope-s", "person", "same")) == {"s1"}


# --- the channel that delivered the ask is told; the door names its terminal -------------


class _StubChannel(AddressingChannel):
    """A neutral channel that records each settle on a ledger it shares with the door's fires."""

    def __init__(self, ledger: list[tuple[Any, ...]], *, fail_first: bool = False) -> None:
        self.ledger = ledger
        self.settled: list[Any] = []
        self._fail_first = fail_first

    async def deliver(self, delivery: Any) -> SendOutcome:
        return self.outcome(delivery, [])

    async def notify(self, notification: Any) -> SendOutcome:
        return self.outcome(notification, [])

    async def settle(self, settlement: Any) -> None:
        self.settled.append(settlement)
        self.ledger.append(("settle", settlement.interaction_id, settlement.end))
        if self._fail_first and len(self.settled) == 1:
            from tai42_contract.channels import ChannelDeliveryError

            raise ChannelDeliveryError("store unreachable", retryable=True)


class _PlainChannel(AddressingChannel):
    """A neutral channel that keeps and shows nothing of a question, so it omits the ``settle`` member."""

    async def deliver(self, delivery: Any) -> SendOutcome:
        return self.outcome(delivery, [])

    async def notify(self, notification: Any) -> SendOutcome:
        return self.outcome(notification, [])


def _channels(**channels: Any) -> Any:
    from tai42_skeleton.channels.registry import ChannelRegistry

    registry = ChannelRegistry()
    for name, channel in channels.items():
        registry.register(name, channel)
    return registry


def _ledger_tools(monkeypatch, ledger: list[tuple[Any, ...]], channels: Any) -> _Tools:
    def _deliver(arguments: dict[str, Any]) -> None:
        ledger.append(("deliver", arguments["status"]))

    return _wire_tools(monkeypatch, {"deliver_tool": _deliver}, channels=channels)


_ADDRESS = DeliveryAddress(tool="deliver_tool", context=None)


async def test_kill_settles_the_channel_delivery_withdrawn_before_firing_the_terminal(
    wired, monkeypatch, kill_handlers
):
    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger)
    _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    _register(_recording_handler([]))
    k1 = await _add_park(wired, iid="k1", delivery=_ADDRESS, run_delivery_id="rd-w1", channel="stub", recipient="r1")

    assert await kill_park(wired.fake, wired.store, "k1", "kg", reason="cancelled") == "pruned"

    assert stub.settled == [_withdrawn(k1)]
    # The channel's hold is free before the door's terminal is fired.
    assert [entry[0] for entry in ledger] == ["settle", "deliver"]
    assert not await _kill_due_present(wired, "k1")


async def test_kill_of_a_run_less_park_settles_the_channel_delivery(wired, monkeypatch, kill_handlers):
    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger)
    _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    rl1 = await _add_park(wired, iid="rl1", delivery=None, run_delivery_id=None, channel="stub", recipient="r1")

    assert await kill_park(wired.fake, wired.store, "rl1", "kg", reason="cancelled") == "pruned"

    assert stub.settled == [_withdrawn(rl1)]
    assert await wired.store.get_state(wired.fake, "rl1") is None
    # A run-less park has no run to deliver a terminal to.
    assert ledger == [("settle", "rl1", "withdrawn")]


async def test_kill_settles_from_the_identity_the_delivery_went_from(wired, monkeypatch, kill_handlers):
    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger, fail_first=True)
    _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    _register(_recording_handler([]))
    park = await _add_park(
        wired,
        iid="si",
        delivery=_ADDRESS,
        run_delivery_id="rd-si",
        channel="stub",
        recipient="r1",
        sender_identity="acme",
    )

    assert await kill_park(wired.fake, wired.store, "si", "kg", reason="cancelled") == "pruned"
    await wired.fake.zadd(wired.store.settle_due_index_key, {"si": 0})
    assert await reaper_module.redeliver_due_settles_once() == 1

    # The kill's settle and its redelivery off the settle-due record both name the delivery's identity.
    assert [settled.sender_identity for settled in stub.settled] == ["acme"] * 2
    assert stub.settled == [_withdrawn(park)] * 2


async def test_kill_without_a_channel_or_without_the_member_settles_nothing(wired, monkeypatch, kill_handlers):
    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger)
    _ledger_tools(monkeypatch, ledger, _channels(stub=stub, plain=_PlainChannel()))
    _register(_recording_handler([]))
    await _add_park(wired, iid="inbox", delivery=_ADDRESS, run_delivery_id="rd-in")
    await _add_park(wired, iid="plain", delivery=_ADDRESS, run_delivery_id="rd-pl", channel="plain", recipient="r1")

    assert await kill_park(wired.fake, wired.store, "inbox", "kg", reason="cancelled") == "pruned"
    assert await kill_park(wired.fake, wired.store, "plain", "kg", reason="cancelled") == "pruned"

    # Neither ask reached a channel's ``settle``; both terminals were still delivered.
    assert stub.settled == []
    assert [entry[0] for entry in ledger] == ["deliver", "deliver"]


async def test_kill_of_an_unknown_channel_delivers_its_terminal_and_leaves_the_settle_owed(
    wired, monkeypatch, kill_handlers, caplog
):
    from tai42_skeleton.channels import settle as settle_module

    ledger: list[tuple[Any, ...]] = []
    _ledger_tools(monkeypatch, ledger, _channels())
    fired: list[tuple[str, str]] = []
    _register(_recording_handler(fired))
    await _add_park(wired, iid="gone1", delivery=_ADDRESS, run_delivery_id="rd-g", channel="gone", recipient="r1")

    assert await kill_park(wired.fake, wired.store, "gone1", "kg", reason="cancelled") == "pruned"

    # The teardown and the terminal never wait on the settle: the key fired, the terminal delivered,
    # the kill-due cleared; the settle stays owed for the reaper's settle leg, its fault logged.
    assert fired == [("gone1", "cancelled")]
    assert ledger == [("deliver", PARK_COMPLETION_FAILED)]
    assert not await _kill_due_present(wired, "gone1")
    assert await wired.store.read_settle_due(wired.fake, "gone1") is not None
    assert any(r.name == settle_module.__name__ and r.levelname == "ERROR" for r in caplog.records)


async def test_a_kill_whose_settle_faults_completes_and_the_settle_leg_settles_again(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger, fail_first=True)
    _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    _register(_recording_handler([]))
    wr = await _add_park(wired, iid="wr", delivery=_ADDRESS, run_delivery_id="rd-wr", channel="stub", recipient="r1")

    result = await kill_park(
        wired.fake, wired.store, "wr", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN
    )

    assert result == "pruned"
    assert ledger == [("settle", "wr", "withdrawn"), ("deliver", PARK_COMPLETION_WITHDRAWN)]
    assert not await _kill_due_present(wired, "wr")
    assert await wired.store.read_settle_due(wired.fake, "wr") is not None

    await wired.fake.zadd(wired.store.settle_due_index_key, {"wr": 0})
    assert await reaper_module.redeliver_due_settles_once() == 1

    assert stub.settled == [_withdrawn(wr)] * 2
    assert ledger == [
        ("settle", "wr", "withdrawn"),
        ("deliver", PARK_COMPLETION_WITHDRAWN),
        ("settle", "wr", "withdrawn"),
    ]
    assert await wired.store.read_settle_due(wired.fake, "wr") is None


async def test_a_run_less_kill_whose_settle_faults_leaves_the_settle_owed(wired, monkeypatch, kill_handlers):
    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger, fail_first=True)
    _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    await _add_park(wired, iid="rlf", delivery=None, run_delivery_id=None, channel="stub", recipient="r1")

    assert await kill_park(wired.fake, wired.store, "rlf", "kg", reason="cancelled") == "pruned"

    assert ledger == [("settle", "rlf", "withdrawn")]
    assert await wired.store.get_state(wired.fake, "rlf") is None
    assert await wired.store.read_settle_due(wired.fake, "rlf") is not None


async def test_kill_due_record_carries_the_door_s_terminal(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    from tai42_skeleton.interactions.store import KillDue, serde

    ledger: list[tuple[Any, ...]] = []
    _ledger_tools(monkeypatch, ledger, _channels(stub=_StubChannel(ledger)))
    _register(_recording_handler([]))
    await _add_park(wired, iid="kd", delivery=_ADDRESS, run_delivery_id="rd-kd", channel="stub", recipient="r1")
    monkeypatch.setattr(kill_module, "_finish_kill", _never_finished)

    result = await kill_park(
        wired.fake, wired.store, "kd", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN
    )
    assert result == "pruned"

    raw = await wired.fake.hgetall(wired.store.kill_due_key("kd"))
    fields = {serde.as_str(k): serde.as_str(v) for k, v in raw.items()}
    assert fields["terminal"] == PARK_COMPLETION_WITHDRAWN
    due = await wired.store.claim_kill_retry(wired.fake, "kd", datetime.now(UTC) + timedelta(hours=1), 1000, 60_000)
    assert isinstance(due, KillDue)
    assert due.terminal == PARK_COMPLETION_WITHDRAWN


async def _never_finished(*args: Any, **kwargs: Any) -> None:
    """Stand in for the kill's completion so its kill-due record stands to be read."""


async def test_kill_due_without_terminal_is_a_loud_read_error(wired):
    await wired.fake.hset(
        wired.store.kill_due_key("noterm"),
        mapping={
            "reason": "cancelled",
            "attempts": "0",
            "deadline_ms": str(int(datetime.now(UTC).timestamp() * 1000) + 3_600_000),
            "run_delivery_id": "rd-nt",
        },
    )
    await wired.fake.zadd(wired.store.kill_due_index_key, {"noterm": 0})

    with pytest.raises(KeyError, match="terminal"):
        await wired.store.claim_kill_retry(wired.fake, "noterm", datetime.now(UTC), 1000, 60_000)


async def test_cancel_delivers_the_withdrawn_terminal(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="cw", delivery=_ADDRESS, run_delivery_id="rd-cw")

    await kill_park(wired.fake, wired.store, "cw", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)

    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert len(fires) == 1
    assert fires[0]["arguments"]["status"] == PARK_COMPLETION_WITHDRAWN
    assert fires[0]["arguments"]["completion_id"] == run_completion_id("rd-cw")


async def test_withdrawn_receiver_less_kill_writes_no_waiting_outcome_but_leaves_the_subject_index(
    wired, monkeypatch, kill_handlers
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN, InteractionResponse

    _wire_tools(monkeypatch, {})
    _register(_recording_handler([]))
    candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pW"})
    await _add_park(wired, iid="rw", delivery=None, run_delivery_id="rd-rw", candidates=candidates)
    # Answered: the entry is now ``running`` and keeps its subject-index membership while it drives.
    now = datetime.now(UTC)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="rw", answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    parks_key = wired.store.subject_parks_key("agent", "a", "person", "pW")
    assert await wired.fake.smembers(parks_key)

    await kill_park(wired.fake, wired.store, "rw", "kg", reason="person_erased", terminal=PARK_COMPLETION_WITHDRAWN)

    # A deliberate takedown has no outcome for anyone to take, and the run left the subject index.
    assert await wired.store.claim_outcome(wired.fake, run_completion_id("rd-rw")) is None
    assert await wired.fake.smembers(parks_key) == set()


async def test_cancel_door_passes_the_withdrawn_terminal(wired, monkeypatch):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    from tai42_skeleton.operations import interactions as ops

    monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(ops, "interactions_settings", lambda: wired.settings)
    terminals: list[Any] = []

    async def _spy(r, store, interaction_id, group_id, *, reason, act_on=None, terminal=None):
        terminals.append(terminal)
        return "pruned"

    monkeypatch.setattr(ops, "kill_park", _spy)
    await _add_park(wired, iid="cdw", delivery=None, run_delivery_id="rd-cdw")
    with bound_caller_identity("answerer-x", is_admin=True):
        await ops.cancel_interaction("cdw")
    assert terminals == [PARK_COMPLETION_WITHDRAWN]


async def test_visit_cancel_passes_the_withdrawn_terminal(wired, monkeypatch):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    from tai42_skeleton.interactions import visit as visit_module

    monkeypatch.setattr(visit_module, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: wired.settings)
    calls: list[tuple[str, str, Any]] = []

    async def _spy(r, store, interaction_id, group_id, *, reason, act_on=None, terminal=None):
        calls.append((interaction_id, reason, terminal))
        return "pruned"

    monkeypatch.setattr(visit_module, "kill_park", _spy)
    await visit_module._cancel_all(wired.store, ["v1"], {"v1": {"group_id": "kg"}})
    assert calls == [("v1", "cancelled", PARK_COMPLETION_WITHDRAWN)]


async def test_cancel_parks_for_thread_passes_the_withdrawn_terminal(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    from tai42_skeleton.interactions.helper import cancel_parks_for_thread

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="tw", delivery=_ADDRESS, run_delivery_id="rd-tw", thread_id="bridge:chat:w")

    assert await cancel_parks_for_thread("bridge:chat:w", reason="thread_deleted") == ["tw"]

    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert [f["arguments"]["status"] for f in fires] == [PARK_COMPLETION_WITHDRAWN]


async def test_expiry_kill_passes_the_failed_terminal(wired, monkeypatch, kill_handlers):
    terminals: list[Any] = []

    async def _spy(r, store, interaction_id, group_id, *, reason, act_on=None, terminal=None):
        terminals.append((reason, terminal))
        return "pruned"

    monkeypatch.setattr(reaper_module, "kill_park", _spy)
    monkeypatch.setattr(reaper_module, "_emit_ask_expired_unanswered", _noop_emit)
    past = datetime.now(UTC) - timedelta(seconds=1)
    request = InteractionRequest(
        interaction_id="ef",
        group_id="eg",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("ef"),
        created_at=datetime.now(UTC),
        timeout_at=past,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=past,
        on_expiry="kill",
        run_delivery_id="rd-ef",
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp-1", run_delivery_id="rd-ef")

    assert await reaper_module.reap_expired_parks_once() == 1
    assert terminals == [("expired", PARK_COMPLETION_FAILED)]


async def _noop_emit(*_args: Any, **_kwargs: Any) -> None:
    return None


# --- a kill ends the whole run: every park of the run revoked, every key of it fired ----------

_K1 = "tai42:chained-park:k1"
_K2 = "tai42:chained-park:k2"


def _owning_handler(owned: set[str], seen: list[str], *, not_ready: set[str] | None = None):
    """A neutral driver that owns the keys in ``owned`` and cannot finish yet on those in ``not_ready``."""
    pending = not_ready if not_ready is not None else set()

    async def _handler(key: str, reason: str) -> bool:
        seen.append(key)
        if key in pending:
            raise ParkKillNotReadyError(key, "a drive holds it")
        return key in owned

    _handler.owned = owned  # type: ignore[attr-defined]
    return _handler


async def _removed_events(wired) -> dict[str, dict[str, Any]]:
    events = await wired.fake.xrange(wired.store.events_key)
    return {f["interaction_id"]: f for _id, f in events if f["type"] == "interaction.removed"}


async def _redeliver(wired, iid: str) -> int:
    """Make ``iid``'s kill-due record due now and run one reaper pass over the kill-due index."""
    await wired.fake.zadd(wired.store.kill_due_index_key, {iid: 0})
    return await reaper_module.redeliver_due_kills_once()


def _deliver_statuses(tools: _Tools) -> list[str]:
    return [c["arguments"]["status"] for c in tools.calls if c["key"] == "deliver_tool"]


# --- the takedown of a run only while a question of it is pending ------------------------


async def _answer(wired, iid: str) -> None:
    """Record an answer to ``iid``, as the answer door's claim does: its continuation-due record enqueued."""
    from tai42_contract.interactions import InteractionResponse

    now = datetime.now(UTC)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id=iid, answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )


def _answer_after_the_read(monkeypatch, wired, iid: str) -> None:
    """Answer ``iid`` between the read of the run's pending parks and the kill's claim of it."""
    from tai42_skeleton.interactions.store import InteractionStore

    read = InteractionStore.pending_run_members

    async def _read_then_answer(self, r, run_delivery_id: str, *, excluding: str | None = None) -> list[str]:
        pending = await read(self, r, run_delivery_id, excluding=excluding)
        await _answer(wired, iid)
        return pending

    monkeypatch.setattr(InteractionStore, "pending_run_members", _read_then_answer)


async def test_kill_run_if_pending_takes_the_whole_run_down(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _add_park(wired, iid="q1", delivery=_ADDRESS, run_delivery_id="rd-p")
    await _add_park(wired, iid="q2", delivery=_ADDRESS, run_delivery_id="rd-p")
    await _add_park(wired, iid="other", delivery=_ADDRESS, run_delivery_id="rd-other")

    taken = await kill_module.kill_run_if_pending("rd-p", reason="superseded", terminal=PARK_COMPLETION_WITHDRAWN)

    assert taken is True
    assert sorted(record) == [("q1", "superseded"), ("q2", "superseded")]
    assert await wired.store.get_state(wired.fake, "q1") is None
    assert await wired.store.get_state(wired.fake, "q2") is None
    assert await wired.store.run_killed(wired.fake, "rd-p")
    # The run's terminal is the door's, every fire keyed by the run's one completion id.
    assert set(_deliver_statuses(tools)) == {PARK_COMPLETION_WITHDRAWN}
    assert {c["arguments"]["completion_id"] for c in tools.calls if c["key"] == "deliver_tool"} == {
        run_completion_id("rd-p")
    }
    # Another run is untouched.
    assert await wired.store.get_state(wired.fake, "other") is not None
    assert not await wired.store.run_killed(wired.fake, "rd-other")


async def test_kill_run_if_pending_marks_every_pending_question_of_the_run_withdrawn(wired, monkeypatch, kill_handlers):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    for iid in ("q1", "q2", "done"):
        await _add_park(wired, iid=iid, delivery=_ADDRESS, run_delivery_id="rd-m")
    await _add_park(wired, iid="other", delivery=_ADDRESS, run_delivery_id="rd-other")
    await _answer(wired, "done")

    assert await kill_module.kill_run_if_pending("rd-m", reason="superseded") is True

    marks = {iid: await wired.store.withdrawn_mark(wired.fake, iid) for iid in ("q1", "q2", "done", "other")}
    assert marks == {"q1": "superseded", "q2": "superseded", "done": None, "other": None}


async def test_a_redelivered_kill_marks_the_questions_its_first_pass_never_reached(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.store import InteractionStore

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="q1", delivery=_ADDRESS, run_delivery_id="rd-m")
    await _add_park(wired, iid="q2", delivery=_ADDRESS, run_delivery_id="rd-m")
    run_members = InteractionStore.run_members

    async def unreachable(self, r, run_delivery_id: str) -> list[str]:
        raise RuntimeError("the store is unreachable")

    monkeypatch.setattr(InteractionStore, "run_members", unreachable)
    assert await kill_module.kill_run_if_pending("rd-m", reason="superseded") is True
    monkeypatch.setattr(InteractionStore, "run_members", run_members)
    [revoked] = [iid for iid in ("q1", "q2") if await wired.store.get_state(wired.fake, iid) is None]

    assert await _redeliver(wired, revoked) == 1

    for iid in ("q1", "q2"):
        assert await wired.store.get_state(wired.fake, iid) is None
        assert await wired.store.withdrawn_mark(wired.fake, iid) == "superseded"


async def test_a_question_taken_down_past_its_deadline_is_left_unmarked(wired, monkeypatch, kill_handlers):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="q1", delivery=_ADDRESS, run_delivery_id="rd-m")
    past = datetime.now(UTC) - timedelta(seconds=1)
    await wired.fake.hset(wired.store.state_key("q1"), "timeout_at", past.isoformat())

    assert await kill_module.kill_run_if_pending("rd-m", reason="superseded") is True

    assert await wired.store.withdrawn_mark(wired.fake, "q1") is None


async def test_kill_run_if_pending_passes_over_a_question_answered_in_the_claim_window(
    wired, monkeypatch, kill_handlers
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _add_park(wired, iid="a1", delivery=_ADDRESS, run_delivery_id="rd-w")
    await _add_park(wired, iid="b1", delivery=_ADDRESS, run_delivery_id="rd-w")
    _answer_after_the_read(monkeypatch, wired, "a1")

    taken = await kill_module.kill_run_if_pending("rd-w", reason="superseded", terminal=PARK_COMPLETION_WITHDRAWN)

    # a1, read first, was answered before its claim and passed over; b1, still pending, took the run down.
    assert taken is True
    assert await wired.store.run_killed(wired.fake, "rd-w")
    assert await wired.store.get_state(wired.fake, "b1") is None
    assert ("b1", "superseded") in record
    assert set(_deliver_statuses(tools)) == {PARK_COMPLETION_WITHDRAWN}


async def test_kill_run_if_pending_answers_false_when_its_only_question_was_answered_in_the_claim_window(
    wired, monkeypatch, kill_handlers
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _add_park(wired, iid="solo", delivery=_ADDRESS, run_delivery_id="rd-s")
    _answer_after_the_read(monkeypatch, wired, "solo")

    assert await kill_module.kill_run_if_pending("rd-s", reason="superseded") is False

    # Nothing torn down: the answer's own continuation owns the run.
    assert record == []
    assert _deliver_statuses(tools) == []
    assert await wired.store.continuation_due_present(wired.fake, "solo")
    assert not await wired.store.run_killed(wired.fake, "rd-s")


async def test_kill_run_if_pending_answers_false_when_no_question_of_the_run_is_pending(
    wired, monkeypatch, kill_handlers
):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    record: list[tuple[str, str]] = []
    _register(_recording_handler(record))
    await _add_park(wired, iid="done", delivery=_ADDRESS, run_delivery_id="rd-a")
    await _answer(wired, "done")

    assert await kill_module.kill_run_if_pending("rd-a", reason="superseded") is False
    assert await kill_module.kill_run_if_pending("rd-none", reason="superseded") is False

    assert record == []
    assert _deliver_statuses(tools) == []
    assert await wired.store.continuation_due_present(wired.fake, "done")
    assert not await wired.store.run_killed(wired.fake, "rd-a")


async def test_kill_run_if_pending_answers_false_on_an_unconfigured_store(wired, monkeypatch, kill_handlers):
    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    await _add_park(wired, iid="q", delivery=_ADDRESS, run_delivery_id="rd-u")
    monkeypatch.setattr(kill_module, "interactions_store_configured", lambda: False)

    assert await kill_module.kill_run_if_pending("rd-u", reason="superseded") is False

    assert _deliver_statuses(tools) == []
    assert await wired.store.get_state(wired.fake, "q") is not None


async def test_a_kill_of_a_nested_park_takes_the_runs_own_ask_down_and_resumes_nothing(
    wired, monkeypatch, kill_handlers
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger)
    tools = _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    seen: list[str] = []
    _register(_owning_handler({"p1", _K1}, seen), tool="agent_resume")
    _register(_owning_handler({"A"}, seen), tool="child_resume")
    # p1 is the run's own ask; A is the ask of the run nested under the call p1's run waits on (K1).
    p1 = await _add_park(
        wired,
        iid="p1",
        delivery=_ADDRESS,
        run_delivery_id="rd-n",
        channel="stub",
        recipient="r1",
        continuation_tool="agent_resume",
    )
    a = await _add_park(
        wired,
        iid="A",
        delivery=_ADDRESS,
        run_delivery_id="rd-n",
        channel="stub",
        recipient="r2",
        chain_keys=[_K1],
        continuation_tool="child_resume",
    )

    result = await kill_park(wired.fake, wired.store, "A", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)

    assert result == "pruned"
    assert await wired.store.get_state(wired.fake, "p1") is None
    assert (await _removed_events(wired))["p1"]["reason"] == "cancelled"
    assert stub.settled == [
        _withdrawn(a),
        _withdrawn(p1),
    ]
    # A's own completion first, then the caller waiting on its call, then the run's other park.
    assert seen == ["A", _K1, "p1"]
    fires = [c for c in tools.calls if c["key"] == "deliver_tool"]
    assert fires
    assert {f["arguments"]["status"] for f in fires} == {PARK_COMPLETION_WITHDRAWN}
    assert {f["arguments"]["completion_id"] for f in fires} == {run_completion_id("rd-n")}
    assert not await _kill_due_present(wired, "A")
    assert not await _kill_due_present(wired, "p1")
    assert await wired.store.run_killed(wired.fake, "rd-n")


async def test_every_park_of_the_run_is_revoked_before_any_driver_is_told(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN, RunTerminalFailed

    def _aborted_replay(_arguments: dict[str, Any]) -> None:
        raise RunTerminalFailed({"status": "aborted", "reason": "cancelled"})

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None, "resume_tool": _aborted_replay})
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    observed: dict[str, Any] = {}

    async def _handler(key: str, reason: str) -> bool:
        if key == "a1":
            observed["b1_state"] = await wired.store.get_state(wired.fake, "b1")
            observed["b1_ticket"] = await wired.store.continuation_due_present(wired.fake, "b1")
            # The person's answer to b1 was claimed before the kill landed: its resume drives now, after
            # the driver ended the step, and lands on the aborted record.
            await drive_resumed_run(
                wired, tool="resume_tool", interaction_id="b1", delivery=_ADDRESS, run_delivery_id="rd-r", ticket=False
            )
        return True

    _register(_handler)
    await _add_park(wired, iid="a1", delivery=_ADDRESS, run_delivery_id="rd-r")
    await _add_park(wired, iid="b1", delivery=_ADDRESS, run_delivery_id="rd-r")

    await kill_park(wired.fake, wired.store, "a1", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)

    assert observed == {"b1_state": None, "b1_ticket": False}
    assert PARK_COMPLETION_FAILED not in _deliver_statuses(tools)
    assert set(_deliver_statuses(tools)) == {PARK_COMPLETION_WITHDRAWN}


async def test_a_member_not_ready_does_not_fail_the_door(wired, monkeypatch, kill_handlers, caplog):
    import logging

    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    ledger: list[tuple[Any, ...]] = []
    stub = _StubChannel(ledger)
    tools = _ledger_tools(monkeypatch, ledger, _channels(stub=stub))
    not_ready = {"A"}
    _register(_owning_handler({"p1", "A", _K1}, [], not_ready=not_ready))
    p1 = await _add_park(wired, iid="p1", delivery=_ADDRESS, run_delivery_id="rd-m", channel="stub", recipient="r1")
    await _add_park(wired, iid="A", delivery=_ADDRESS, run_delivery_id="rd-m", chain_keys=[_K1])

    with caplog.at_level(logging.WARNING):
        result = await kill_park(
            wired.fake, wired.store, "p1", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN
        )

    assert result == "pruned"
    assert await wired.store.get_state(wired.fake, "p1") is None
    assert stub.settled == [_withdrawn(p1)]
    assert _deliver_statuses(tools) == [PARK_COMPLETION_WITHDRAWN]
    assert not await _kill_due_present(wired, "p1")
    assert await _kill_due_present(wired, "A")
    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING and "'A'" in rec.getMessage()]
    assert len(warnings) == 1

    not_ready.clear()
    assert await _redeliver(wired, "A") == 1
    assert not await _kill_due_present(wired, "A")


async def test_a_chained_call_nobody_owns_keeps_the_parks_record_until_it_is_owned(
    wired, monkeypatch, kill_handlers, caplog
):
    import logging

    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    seen: list[str] = []
    _register(_owning_handler({"A"}, seen))
    await _add_park(wired, iid="A", delivery=_ADDRESS, run_delivery_id="rd-c", chain_keys=[_K1])

    with caplog.at_level(logging.WARNING):
        assert (
            await kill_park(wired.fake, wired.store, "A", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)
            == "pruned"
        )
    assert await _kill_due_present(wired, "A")
    assert any(rec.levelno == logging.WARNING and _K1 in rec.getMessage() for rec in caplog.records)
    assert _deliver_statuses(tools) == []

    # The caller's driver records its wait on the call: now it owns the key.
    owner_seen: list[str] = []
    _register(_owning_handler({_K1}, owner_seen), tool="caller_resume")
    await kill_handlers["caller_resume"].park(_K1)
    assert await _redeliver(wired, "A") == 1

    assert _K1 in owner_seen
    assert _deliver_statuses(tools) == [PARK_COMPLETION_WITHDRAWN]
    assert not await _kill_due_present(wired, "A")


async def _park_own_ask_under_its_own_routing(wired) -> str:
    """A run's tool body asks directly under the routing its dispatcher bound for the call; return the park id."""
    from tai42_contract.interactions import (
        ChainedResume,
        SuspendedInteraction,
        reset_chained_resume,
        reset_park_completion,
        reset_resume_continuation_tool,
        set_chained_resume,
        set_park_completion,
        set_resume_continuation_tool,
    )
    from tai42_contract.tools import tool_call_frame

    from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.interactions import ask

    completion = set_park_completion("deliver_tool")
    run_face = set_resume_continuation_tool("resume_tool")
    identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    try:
        with tool_call_frame():
            routing = set_chained_resume(ChainedResume(delivery_tool="deliver_chained", chain_key=_K1, asked_by=("a",)))
            try:
                parked = await ask("proceed?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
            finally:
                reset_chained_resume(routing)
    finally:
        reset_execution_identity(identity)
        reset_resume_continuation_tool(run_face)
        reset_park_completion(completion)
    assert isinstance(parked, SuspendedInteraction)
    return parked.interaction_id


@pytest.mark.parametrize("door", ["cancel", "expiry"])
async def test_a_kill_of_a_park_adopted_by_the_run_that_minted_the_routing_completes_on_the_first_delivery(
    wired, monkeypatch, kill_handlers, door
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    from tai42_skeleton.interactions.store import KILL_ACT_ON_PENDING

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    iid = await _park_own_ask_under_its_own_routing(wired)
    seen: list[str] = []
    _register(_owning_handler({iid}, seen))
    await kill_handlers["resume_tool"].park(iid)

    if door == "cancel":
        await kill_park(wired.fake, wired.store, iid, None, reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)
        terminal = PARK_COMPLETION_WITHDRAWN
    else:
        await kill_park(
            wired.fake,
            wired.store,
            iid,
            None,
            reason="expired",
            act_on=KILL_ACT_ON_PENDING,
            terminal=PARK_COMPLETION_FAILED,
        )
        terminal = PARK_COMPLETION_FAILED

    # The run's own ask records nothing of the call it was raised in: its driver owns the one key.
    assert seen == [iid]
    assert not await _kill_due_present(wired, iid)
    assert _deliver_statuses(tools) == [terminal]


async def test_a_park_whose_driver_has_not_persisted_keeps_its_record(wired, monkeypatch, kill_handlers, caplog):
    import logging

    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    owned: set[str] = set()
    _register(_owning_handler(owned, []))
    await _add_park(wired, iid="A", delivery=_ADDRESS, run_delivery_id="rd-np")

    with caplog.at_level(logging.WARNING):
        assert (
            await kill_park(wired.fake, wired.store, "A", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)
            == "pruned"
        )
    assert await _kill_due_present(wired, "A")
    assert any(rec.levelno == logging.WARNING and "'A'" in rec.getMessage() for rec in caplog.records)

    # The driver's persist lands: it holds the park now.
    owned.add("A")
    await kill_handlers["resume_tool"].park("A")
    assert await _redeliver(wired, "A") == 1
    assert _deliver_statuses(tools) == [PARK_COMPLETION_WITHDRAWN]
    assert not await _kill_due_present(wired, "A")


async def test_the_visit_cancel_runs_start_when_a_member_is_not_ready(wired, monkeypatch, kill_handlers):
    from tai42_kit.utils.state_context import state_context

    from tai42_skeleton.interactions import visit as visit_module

    monkeypatch.setattr(visit_module, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: wired.settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_owning_handler({"p1", "A"}, [], not_ready={"A"}))
    candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pV"})
    await _add_park(wired, iid="p1", delivery=_ADDRESS, run_delivery_id="rd-v", candidates=candidates, to="caller")
    await _add_park(wired, iid="A", delivery=_ADDRESS, run_delivery_id="rd-v", candidates=candidates, to="caller")

    async def _start(_extras: Any) -> dict[str, int]:
        return {"ok": 1}

    context = StateContext(
        door="api:conversations-messages",
        candidates=candidates,
        thread=None,
        actor="u-1",
        turn_id="t-1",
        inbound_id="in-1",
    )
    with state_context(context):
        outcome = await visit_module.visit(target_name="a", cancel=["p1"], resume=[], start=_start, extras={})

    assert outcome.action == "started"
    assert outcome.result == {"ok": 1}
    assert await wired.store.get_state(wired.fake, "p1") is None
    assert await _kill_due_present(wired, "A")


async def test_the_cancel_door_answers_200_then_404_when_a_member_is_not_ready(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.operations import NotFoundError
    from tai42_skeleton.operations import interactions as ops

    monkeypatch.setattr(ops, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(ops, "interactions_settings", lambda: wired.settings)
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_owning_handler({"p1", "A"}, [], not_ready={"A"}))
    await _add_park(wired, iid="p1", delivery=_ADDRESS, run_delivery_id="rd-cd2")
    await _add_park(wired, iid="A", delivery=_ADDRESS, run_delivery_id="rd-cd2")

    with bound_caller_identity("answerer-x", is_admin=True):
        assert await ops.cancel_interaction("p1") == {"interaction_id": "p1", "status": "cancelled"}
    with pytest.raises(NotFoundError), bound_caller_identity("answerer-x", is_admin=True):
        await ops.cancel_interaction("p1")
    assert await _kill_due_present(wired, "A")


async def test_kill_walk_skips_a_run_member_that_reads_gone(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    seen: list[str] = []
    _register(_owning_handler({"a1", "b1"}, seen))
    await _add_park(wired, iid="a1", delivery=_ADDRESS, run_delivery_id="rd-gn")
    await _add_park(wired, iid="b1", delivery=_ADDRESS, run_delivery_id="rd-gn")
    # b1's state aged out and no ticket stands: its run-index member names nothing live.
    await wired.fake.delete(wired.store.state_key("b1"))

    assert (
        await kill_park(wired.fake, wired.store, "a1", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)
        == "pruned"
    )

    assert seen == ["a1"]
    assert _deliver_statuses(tools) == [PARK_COMPLETION_WITHDRAWN]
    assert not await _kill_due_present(wired, "a1")
    assert not await _kill_due_present(wired, "b1")


async def test_kill_due_redelivery_walks_the_run_index(wired, monkeypatch, kill_handlers):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="a1", delivery=_ADDRESS, run_delivery_id="rd-rd")
    await _add_park(wired, iid="b1", delivery=_ADDRESS, run_delivery_id="rd-rd")
    # A crash right after a1's revoke MULTI: a1's kill-due record stands, b1 is still parked.
    await wired.store.enqueue_kill(
        wired.fake,
        "a1",
        "kg",
        delivery=_ADDRESS,
        run_delivery_id="rd-rd",
        subjects=None,
        reason="cancelled",
        horizon=3600,
        first_attempt_at_ms=0,
        terminal=PARK_COMPLETION_WITHDRAWN,
        continuation_tool="resume_tool",
        identity="svc-key",
        fingerprint="fp",
    )
    assert await wired.store.get_state(wired.fake, "b1") is not None

    assert await _redeliver(wired, "a1") == 1

    assert await wired.store.get_state(wired.fake, "b1") is None
    assert set(_deliver_statuses(tools)) == {PARK_COMPLETION_WITHDRAWN}
    assert not await _kill_due_present(wired, "a1")
    assert not await _kill_due_present(wired, "b1")


async def test_expiry_kill_takes_down_the_whole_run_with_the_failed_terminal(wired, monkeypatch, kill_handlers):
    from tai42_skeleton.interactions.store import KILL_ACT_ON_PENDING

    tools = _wire_tools(monkeypatch, {})
    seen: list[str] = []
    _register(_owning_handler({"a1", "b1"}, seen))
    candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pX2"})
    await _add_park(wired, iid="a1", delivery=None, run_delivery_id="rd-ex", candidates=candidates)
    await _add_park(wired, iid="b1", delivery=None, run_delivery_id="rd-ex", candidates=candidates)

    await kill_park(
        wired.fake,
        wired.store,
        "a1",
        "kg",
        reason="expired",
        act_on=KILL_ACT_ON_PENDING,
        terminal=PARK_COMPLETION_FAILED,
    )

    assert await wired.store.get_state(wired.fake, "b1") is None
    assert seen == ["a1", "b1"]
    assert tools.calls == []
    # One run, one terminal: the waiting outcome is keyed by the run's completion id and written once.
    outcome = await wired.store.claim_outcome(wired.fake, run_completion_id("rd-ex"))
    assert outcome is not None
    assert outcome.status == "failed"
    assert await wired.store.claim_outcome(wired.fake, run_completion_id("rd-ex")) is None


async def test_a_run_waiting_on_two_steps_is_ended_once_and_a_redelivery_leaves_it_ended(
    wired, monkeypatch, kill_handlers
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    seen: list[str] = []
    not_ready = {"b1"}
    _register(_owning_handler({"a1", "b1", _K1}, seen, not_ready=not_ready))
    # Two asks of the run nested under the same call: the run waiting on the call waits on both.
    await _add_park(wired, iid="a1", delivery=_ADDRESS, run_delivery_id="rd-lk", chain_keys=[_K1])
    await _add_park(wired, iid="b1", delivery=_ADDRESS, run_delivery_id="rd-lk", chain_keys=[_K1])

    await kill_park(wired.fake, wired.store, "a1", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)

    assert seen == ["a1", _K1, "b1"]
    assert await _kill_due_present(wired, "b1")

    not_ready.clear()
    assert await _redeliver(wired, "b1") == 1

    assert seen == ["a1", _K1, "b1", "b1"]
    assert not await _kill_due_present(wired, "b1")


async def test_a_grandchild_is_reached_through_the_run_index_and_its_lineage_keys_are_fired(
    wired, monkeypatch, kill_handlers
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    seen: list[str] = []
    _register(_owning_handler({"p1", "A", _K1, _K2}, seen))
    await _add_park(wired, iid="p1", delivery=_ADDRESS, run_delivery_id="rd-g2")
    # A is nested under K1 -> K2: the intermediate run owns no platform park of its own.
    await _add_park(wired, iid="A", delivery=_ADDRESS, run_delivery_id="rd-g2", chain_keys=[_K1, _K2])

    await kill_park(wired.fake, wired.store, "p1", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)

    assert await wired.store.get_state(wired.fake, "A") is None
    # The nearest caller first: the run nested deepest waits on K2, its caller on K1.
    assert seen == ["p1", "A", _K2, _K1]
    assert not await _kill_due_present(wired, "p1")
    assert not await _kill_due_present(wired, "A")


# --- a killed run finishes what its park turn held for its reply unmade -------------------------


@pytest.fixture
def finished(monkeypatch) -> list[str]:
    from tai42_skeleton.interactions import park_turn_writes

    turns: list[str] = []

    async def _finish(turn_id: str) -> int:
        turns.append(turn_id)
        return 1

    monkeypatch.setattr(park_turn_writes, "finish_outcome_writes_unmade", _finish)
    return turns


async def test_a_cancelled_run_finishes_its_park_turns_held_writes_unmade(wired, monkeypatch, kill_handlers, finished):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="hw", delivery=_ADDRESS, run_delivery_id="rd-hw", turn_id="t-1")

    await kill_park(wired.fake, wired.store, "hw", "kg", reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)

    # The withdrawn terminal lands no record whose delivery status could settle the turn.
    assert finished == ["t-1"]
    assert _deliver_statuses(tools) == [PARK_COMPLETION_WITHDRAWN]
    assert not await _kill_due_present(wired, "hw")


async def test_the_visit_cancel_finishes_the_park_turns_held_writes_unmade(wired, monkeypatch, kill_handlers, finished):
    from tai42_skeleton.interactions import visit as visit_module

    monkeypatch.setattr(visit_module, "client_ctx", client_ctx_yielding(wired.fake))
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: wired.settings)
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="vh", delivery=_ADDRESS, run_delivery_id="rd-vh", turn_id="t-4")

    await visit_module._cancel_all(wired.store, ["vh"], {"vh": {"group_id": "kg"}})

    assert finished == ["t-4"]


async def test_a_whole_run_kill_finishes_every_parks_turn(wired, monkeypatch, kill_handlers, finished):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="s1", delivery=_ADDRESS, run_delivery_id="rd-s", turn_id="t-1")
    await _add_park(wired, iid="s2", delivery=_ADDRESS, run_delivery_id="rd-s", turn_id="t-2")

    await kill_park(wired.fake, wired.store, "s1", "kg", reason="cancelled")

    assert sorted(finished) == ["t-1", "t-2"]


async def test_an_expired_run_finishes_its_park_turns_held_writes_unmade(wired, monkeypatch, kill_handlers, finished):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    past = datetime.now(UTC) - timedelta(seconds=1)
    request = InteractionRequest(
        interaction_id="eh",
        group_id="eg",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("eh"),
        created_at=datetime.now(UTC),
        timeout_at=past,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=StateContext(
            door="api:conversations-messages", candidates=_TURN_CANDIDATES, thread=None, turn_id="t-9"
        ),
        expiry_at=past,
        on_expiry="kill",
        run_delivery_id="rd-eh",
        delivery=_ADDRESS,
    )
    await wired.store.add(
        wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp-1", delivery=_ADDRESS, run_delivery_id="rd-eh"
    )

    assert await reaper_module.reap_expired_parks_once() == 1

    assert finished == ["t-9"]


async def test_a_running_entry_whose_state_aged_out_finishes_its_turn_off_the_due_record(
    wired, monkeypatch, kill_handlers, finished
):
    from tai42_contract.interactions import InteractionResponse

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="ah", delivery=_ADDRESS, run_delivery_id="rd-ah", turn_id="t-5")
    now = datetime.now(UTC)
    await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="ah", answer="y", answered_by="op", answered_at=now),
        "kg",
        60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) + 10_000,
    )
    await wired.fake.delete(wired.store.state_key("ah"))

    await kill_park(wired.fake, wired.store, "ah", None, reason="thread_deleted")

    assert finished == ["t-5"]


async def test_a_kill_whose_driver_is_not_ready_has_already_finished_the_turn(
    wired, monkeypatch, kill_handlers, finished, caplog
):
    import logging

    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})

    async def _not_ready(key: str, reason: str) -> bool:
        raise RuntimeError("not torn down yet")

    _register(_not_ready)
    await _add_park(wired, iid="nr", delivery=_ADDRESS, run_delivery_id="rd-nr", turn_id="t-6")

    with caplog.at_level(logging.ERROR):
        assert await kill_park(wired.fake, wired.store, "nr", "kg", reason="cancelled") == "pruned"

    # The turn is finished before any driver is told, so a teardown the reaper later gives up still
    # leaves no held write behind.
    assert finished == ["t-6"]
    assert await _kill_due_present(wired, "nr")


async def test_a_failed_finish_keeps_the_kill_due_record_and_the_reaper_finishes_the_turn(
    wired, monkeypatch, kill_handlers, caplog
):
    import logging

    from tai42_skeleton.interactions import park_turn_writes

    tools = _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    attempts: list[str] = []

    async def _finish(turn_id: str) -> int:
        attempts.append(turn_id)
        if len(attempts) == 1:
            raise ConnectionError("states store down")
        return 1

    monkeypatch.setattr(park_turn_writes, "finish_outcome_writes_unmade", _finish)
    await _add_park(wired, iid="ff", delivery=_ADDRESS, run_delivery_id="rd-ff", turn_id="t-7")

    with caplog.at_level(logging.ERROR):
        assert await kill_park(wired.fake, wired.store, "ff", "kg", reason="cancelled") == "pruned"

    assert attempts == ["t-7"]
    assert await _kill_due_present(wired, "ff")
    assert _deliver_statuses(tools) == []

    assert await _redeliver(wired, "ff") == 1
    assert attempts == ["t-7", "t-7"]
    assert _deliver_statuses(tools) == [PARK_COMPLETION_FAILED]
    assert not await _kill_due_present(wired, "ff")


async def test_a_kill_of_a_park_with_no_turn_finishes_nothing(wired, monkeypatch, kill_handlers, finished):
    _wire_tools(monkeypatch, {"deliver_tool": lambda a: None})
    _register(_recording_handler([]))
    await _add_park(wired, iid="nt", delivery=_ADDRESS, run_delivery_id="rd-nt")

    await kill_park(wired.fake, wired.store, "nt", "kg", reason="cancelled")

    assert finished == []
