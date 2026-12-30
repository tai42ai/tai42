"""Shared wiring for the async-park continuation suites: the store/settings/fake
harness, the detached-fire capture, the async-request builder, the durable
due-record seeder the outbox/redelivery/dispatch tests build on, the drive of a resumed run
through the delivery chokepoint, the wait for the detached continuation tasks, and
the app serving the resume tool under a conversation turn's state context that the visit
suites resume parks in."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from tai42_contract.conversations import channel_door
from tai42_contract.interactions import (
    AnswerFormat,
    DeferredBinding,
    DeliveryAddress,
    InteractionRequest,
    InteractionResponse,
    SuspendedInteraction,
    current_caller_ask_landing,
)
from tai42_contract.states import StateBinding, StateContext, SubjectCandidates
from tai42_kit.time_testing import park_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import (
    InteractionStore,
    callback_claim,
    continuation_due,
    continuation_frame,
    door_delivery,
    waiter_doors,
)
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import drive_end as drive_end_module
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions import kill as kill_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import ContinuationDue
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.runs.chokepoint import get_resume_lineage
from tai42_skeleton.states.context import current_state_context

from .._fakes.interactions_redis import FakeRedis
from .._fakes.mcp_surface import remove_every_surface_tool
from .._fakes.settled_attaches import settled

# The door a conversation turn that parked entered through; its thread is the park's thread.
PARK_DOOR = channel_door("web")


def make_wired(monkeypatch, fake_redis, fake_client_ctx) -> SimpleNamespace:
    settings = InteractionsSettings()
    monkeypatch.setattr(ops, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(ops, "interactions_settings", lambda: settings)
    monkeypatch.setattr(callback_claim, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(callback_claim, "interactions_settings", lambda: settings)
    monkeypatch.setattr(reaper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(reaper_module, "interactions_settings", lambda: settings)
    # The detached fire's own client (the clear of the durable due-record) opens
    # through the continuation module's seam — point it at the same fake.
    monkeypatch.setattr(continuation_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_due, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(delivery_ladder_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_due, "interactions_settings", lambda: settings)
    monkeypatch.setattr(delivery_ladder_module, "interactions_settings", lambda: settings)
    # The whole-run kill opens its own clients (the subject-erase walk, the reaper's kill
    # redelivery clear) and reads the retention horizon; point both at the same fake/settings.
    monkeypatch.setattr(kill_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(kill_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    # A drive's end reads its run's taken-down mark on its own client.
    monkeypatch.setattr(drive_end_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(drive_end_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(door_delivery, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(door_delivery, "interactions_settings", lambda: settings)
    monkeypatch.setattr(waiter_doors, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(waiter_doors, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)
    return SimpleNamespace(settings=settings, store=store, fake=fake_redis)


@asynccontextmanager
async def bind_no_identity(identity, *, bound_fingerprint="", door, owner=None):
    """Stand in for the continuation frame's execution-identity bind, binding nothing."""
    yield


def bind_identity_without_authentication(monkeypatch) -> None:
    """Stand in for the continuation frame's execution-identity bind: bind the stored identity and fingerprint as
    the execution identity, never authenticating the key."""

    @asynccontextmanager
    async def _bind(identity: str, *, bound_fingerprint: str = "", door: str, owner: str | None):
        token = set_execution_identity(CallerIdentity(user_id=identity, key_fingerprint=bound_fingerprint))
        try:
            yield
        finally:
            reset_execution_identity(token)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)


def record_frame_binds(monkeypatch) -> list[tuple[str, str]]:
    """Stand in for the continuation frame's execution-identity bind, recording each rebinding.

    Each entry is the rebound ``(identity, fingerprint)``; the key is never authenticated.
    """
    bound: list[tuple[str, str]] = []

    @asynccontextmanager
    async def _bind(identity, *, bound_fingerprint="", door, owner):
        bound.append((identity, bound_fingerprint))
        yield

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)
    return bound


def make_captured(monkeypatch) -> list[dict]:
    # Capture the detached continuation's frame + dispatch args WITHOUT running the real
    # execution-identity bind / run_tool machinery: the rebound identity is read at the bind,
    # the park's context, lineage and landing from the frame the drive holds.
    calls: list[dict] = []
    bound = record_frame_binds(monkeypatch)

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
        identity, fingerprint = bound[-1]
        calls.append(
            {
                "identity": identity,
                "fingerprint": fingerprint,
                "tool": tool,
                "interaction_id": interaction_id,
                "answer": answer,
                "answered_by": answered_by,
                "park_context": current_state_context(),
                "park_asked_by": park_asked_by,
                "caller_ask_landing": current_caller_ask_landing(),
                "chain_keys": get_resume_lineage(),
                "reply_to_medium_message_id": reply_to_medium_message_id,
                "params": params,
            }
        )
        # A re-park sentinel: non-terminal, so the delivery ladder delivers nothing and the drive
        # only clears the due record — the fire-recording these suites assert stays isolated.
        return SuspendedInteraction(interaction_id=interaction_id)

    monkeypatch.setattr(continuation_module, "_run_continuation", _stub)
    return calls


def async_req(
    store: InteractionStore,
    *,
    iid: str,
    gid: str = "ag",
    expiry_at: datetime | None = None,
    on_expiry: str = "resume",
    state_context: StateContext | None = None,
):
    # These continuation suites exercise the RESUME expiry path (the reaper fires the stored
    # continuation), so ``on_expiry`` defaults to ``"resume"`` here; a kill-path request sets it.
    now = datetime.now(UTC)
    deadline = expiry_at or now + timedelta(hours=1)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=deadline,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=state_context,
        expiry_at=deadline,
        on_expiry=on_expiry,  # type: ignore[arg-type]
    )


async def drain() -> None:
    """Let the detached continuation tasks run two loop ticks, never to their end: a wait on a task still held or one
    that fails past what its test reads."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def await_continuation_tasks() -> None:
    """Wait until every detached continuation task has ended, those a task spawns included.

    A task that raised or was cancelled fails the wait with its exception.
    """
    awaited: set[asyncio.Task] = set()
    while pending := set(continuation_dispatch_module._CONTINUATION_TASKS) - awaited:
        awaited |= pending
        for outcome in await asyncio.gather(*pending, return_exceptions=True):
            if isinstance(outcome, BaseException):
                raise outcome


async def seed_due(
    store, fake, iid, *, answer=None, first_attempt_at_ms=0, answered_by="alice", deadline_ms=None
) -> None:
    # Seed a durable continuation-due record + its index member directly (the shape the
    # atomic claim writes), for redelivery tests that drive the reaper machinery without
    # a full answer round trip. Its resume is owed by ``deadline_ms``, a day out when not given.
    if deadline_ms is None:
        deadline_ms = int(datetime.now(UTC).timestamp() * 1000) + 86_400_000
    await fake.hset(
        store.continuation_due_key(iid),
        mapping={
            "tool": "resume_tool",
            "identity": "svc-key",
            "fingerprint": "fp-1",
            "answer": json.dumps(answer),
            "answered_by": answered_by,
            "attempts": "0",
            "deadline_ms": str(deadline_ms),
        },
    )
    await fake.zadd(store.continuation_due_index_key, {iid: first_attempt_at_ms})


async def owe_continuation(
    wired,
    request: InteractionRequest,
    *,
    fingerprint: str | None = None,
    first_attempt_at_ms: int = 0,
    deadline_ms: int | None = None,
) -> ContinuationDue:
    """Park ``request``, then owe its resume (:func:`owe_parked_continuation`); return its continuation-due record."""
    await wired.store.add(
        wired.fake,
        request,
        idle_ttl=86400,
        continuation_fingerprint=fingerprint,
        delivery=request.delivery,
        run_delivery_id=request.run_delivery_id,
    )
    return await owe_parked_continuation(
        wired, request, first_attempt_at_ms=first_attempt_at_ms, deadline_ms=deadline_ms
    )


async def owe_parked_continuation(
    wired, request: InteractionRequest, *, first_attempt_at_ms: int = 0, deadline_ms: int | None = None
) -> ContinuationDue:
    """Claim the answer of the parked ``request`` and age its state hash out; return its continuation-due record.

    The record is due at ``first_attempt_at_ms``; its ``deadline_ms`` is rewritten where given. It is
    read back through the reaper's claim, its next attempt then put back.
    """
    iid = request.interaction_id
    now = datetime.now(UTC)
    response = InteractionResponse(interaction_id=iid, answer="y", answered_by="op", answered_at=now)
    assert await wired.store.record_answer(
        wired.fake,
        response,
        request.group_id,
        60,
        continuation_horizon=wired.settings.idle_ttl_seconds,
        continuation_first_attempt_at_ms=int(now.timestamp() * 1000) - 1000,
    )
    await wired.fake.delete(wired.store.state_key(iid))
    if deadline_ms is not None:
        await wired.fake.hset(wired.store.continuation_due_key(iid), "deadline_ms", str(deadline_ms))
    due = await wired.store.claim_continuation_retry(wired.fake, iid, now, 0, 0)
    assert isinstance(due, ContinuationDue)
    await wired.fake.zadd(wired.store.continuation_due_index_key, {iid: first_attempt_at_ms})
    return due


async def drive_resumed_run(
    wired,
    *,
    tool: str,
    interaction_id: str = "iid-1",
    delivery: DeliveryAddress | None,
    run_delivery_id: str | None = "rd-1",
    candidates: SubjectCandidates | None = None,
    receives_outcome: bool = False,
    ticket: bool = True,
    park_thread: str | None = "t1",
    park_context: StateContext | None = None,
    resumer_context: StateContext | None = None,
    deferred_binding: StateBinding | None = None,
    session: str | None = None,
) -> Any:
    """Drive the resumed run of park ``interaction_id`` through ``drive_and_deliver`` and answer its result."""
    # A receiver-less drive runs under the continuation-due ticket the answer claim wrote with it;
    # ``ticket=False`` models a ticket the kill seam revoked while the resume drove.
    if ticket and not receives_outcome:
        await seed_due(wired.store, wired.fake, interaction_id)
    deferred: DeferredBinding | None = None
    if deferred_binding is not None:
        assert run_delivery_id is not None, "a deferred binding names the run it belongs to"
        deferred = DeferredBinding(
            attaches=settled(deferred_binding), run_input={}, door_id="door-1", run_delivery_id=run_delivery_id
        )
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool=tool,
        interaction_id=interaction_id,
        answer={"a": 1},
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        resumer_context=resumer_context,
        park_context=park_context or StateContext(door=PARK_DOOR, candidates=None, thread=park_thread),
        park_asked_by=("main",),
        delivery=delivery,
        run_delivery_id=run_delivery_id,
        candidates=candidates,
        receives_outcome=receives_outcome,
        deferred_binding=deferred,
        session=session,
    )


class EvalBarrierRedis(FakeRedis):
    """A fake whose ``eval`` — the phantom-purge call every ``add`` makes AFTER its
    pre-write reads and BEFORE it commits — is a two-party rendezvous: the first
    ``add`` to reach it suspends until the second arrives, so both parks are past
    every read before either writes. That is the exact interleave the concurrent
    same-group TTL race needs: the last committer must not have seen the other
    park's write."""

    def __init__(self) -> None:
        super().__init__()
        self.arrived = 0
        self._both_in = asyncio.Event()

    async def eval(self, script, numkeys, *keys_and_args):
        self.arrived += 1
        if self.arrived >= 2:
            self._both_in.set()
        else:
            await park_until(self._both_in)
        return await super().eval(script, numkeys, *keys_and_args)


def visit_candidates() -> SubjectCandidates:
    """The subject candidates of a turn addressed to agent ``a``, its person ``pA``."""
    return SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA"})


def visit_state_context() -> StateContext:
    """The state context of a conversation turn addressed to agent ``a``."""
    return StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-1", turn_id="t-1"
    )


@asynccontextmanager
async def resume_tool_app(ctx: StateContext | None = None):
    """Serve the resume tool fixture under the state context ``ctx``, the visit state context when none is given."""
    await remove_every_surface_tool()
    manifest = Manifest.model_validate({"tools": [{"title": "resume", "module": "tests.app._fixtures.resume_tool"}]})
    async with instance.app.app_context(manifest):
        with state_context(ctx if ctx is not None else visit_state_context()):
            yield
