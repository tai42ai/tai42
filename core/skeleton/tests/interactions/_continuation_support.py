"""Shared wiring for the async-park continuation suites: the store/settings/fake
harness, the detached-fire capture, the wait for the detached continuation tasks,
the async-request builder, and the durable due-record seeder the
outbox/redelivery/dispatch tests build on."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from tai42_contract.interactions import (
    AnswerFormat,
    InteractionRequest,
    SuspendedInteraction,
    current_caller_ask_landing,
)
from tai42_contract.states import StateContext

from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions import kill as kill_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.runs.chokepoint import get_resume_lineage
from tai42_skeleton.states.context import current_state_context

from .._fakes.interactions_redis import FakeRedis


def configure_interactions_store(monkeypatch) -> None:
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")


def make_wired(monkeypatch, fake_redis, fake_client_ctx) -> SimpleNamespace:
    settings = InteractionsSettings()
    monkeypatch.setattr(ops, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(ops, "interactions_settings", lambda: settings)
    monkeypatch.setattr(reaper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(reaper_module, "interactions_settings", lambda: settings)
    # The detached fire's own client (the clear of the durable due-record) opens
    # through the continuation module's seam — point it at the same fake.
    monkeypatch.setattr(continuation_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(delivery_ladder_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(delivery_ladder_module, "interactions_settings", lambda: settings)
    # The whole-run kill opens its own clients (the subject-erase walk, the reaper's kill
    # redelivery clear) and reads the retention horizon; point both at the same fake/settings.
    monkeypatch.setattr(kill_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(kill_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)
    return SimpleNamespace(settings=settings, store=store, fake=fake_redis)


def record_frame_binds(monkeypatch) -> list[tuple[str, str]]:
    """Stand in for the continuation frame's execution-identity bind, recording each rebinding.

    Each entry is the rebound ``(identity, fingerprint)``; the key is never authenticated.
    """
    bound: list[tuple[str, str]] = []

    @asynccontextmanager
    async def _bind(identity, *, bound_fingerprint="", door, owner):
        bound.append((identity, bound_fingerprint))
        yield

    monkeypatch.setattr(continuation_module, "bind_execution_identity", _bind)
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


async def seed_due(store, fake, iid, *, answer, first_attempt_at_ms, answered_by="alice") -> None:
    # Seed a durable continuation-due record + its index member directly (the shape the
    # atomic claim writes), for redelivery tests that drive the reaper machinery without
    # a full answer round trip.
    await fake.hset(
        store.continuation_due_key(iid),
        mapping={
            "tool": "resume_tool",
            "identity": "svc-key",
            "fingerprint": "fp-1",
            "answer": json.dumps(answer),
            "answered_by": answered_by,
            "attempts": "0",
        },
    )
    await fake.zadd(store.continuation_due_index_key, {iid: first_attempt_at_ms})


class RecordingHooks:
    """Captures every ``on_event`` the reaper emits."""

    def __init__(self) -> None:
        self.events: list[SimpleNamespace] = []

    async def on_event(self, topic, payload, *, tool_kwargs_override=None) -> None:
        self.events.append(SimpleNamespace(topic=topic, payload=payload))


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
            await self._both_in.wait()
        return await super().eval(script, numkeys, *keys_and_args)
