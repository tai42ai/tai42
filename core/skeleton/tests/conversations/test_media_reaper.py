"""The inbound-media retention reaper — the SOLE deleter of an ingested blob + its metadata.

Drives the REAL ``InboundMediaMetaStore`` Lua over ``fakeredis[lua]`` and a fake blob provider, so
the delete ORDER (blob → meta hash → expiry member), the ``FileNotFoundError``-maps-to-proceed
branch, the per-member store-fault branch (member kept + evented), the re-scored-survives case, the
sole-deleter invariant (no hash TTL), the results a converted file owns ending with it, the
unconfigured no-op, and the dead-task readiness wiring are all exercised against the shipped code,
not a stand-in.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis
from tai42_contract.interactions import MediaKind, MediaNotFoundError
from tai42_contract.states import StateContext
from tai42_contract.tools import ReferenceHolder
from tai42_kit.doors import lookup_door
from tai42_kit.doors import registry as door_registry

from tai42_skeleton.app import instance
from tai42_skeleton.app.core_doors import declare_core_doors
from tai42_skeleton.app.lifecycle.lifespan import SYSTEM_DOOR
from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.conversations import media_reaper
from tai42_skeleton.conversations.media_meta import (
    CONVERSION_MEDIA_KIND,
    ConversionOutcome,
    InboundMediaMetaStore,
    OutcomeWrite,
)
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.interactions.media_claims import (
    MediaClaimed,
    claim_media,
    drop_media_claim,
    settle_media_claim,
)
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.settings.media_ingest import media_retention_settings
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.storage import ownership as ownership_module
from tai42_skeleton.template.delete_referees import TemplateDeleteRefereeRegistry

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.template_holders import fresh_referees, hook_referee
from .conftest import media_blob, media_meta_on_fakeredis, put_media_meta

pytestmark = pytest.mark.usefixtures("process_app_bound")


@pytest.fixture(autouse=True)
def _conversations_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")


@pytest.fixture
async def lua_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    async with media_meta_on_fakeredis(monkeypatch) as client:
        yield client


@pytest.fixture
def store(lua_redis: aioredis.FakeRedis) -> InboundMediaMetaStore:
    return InboundMediaMetaStore(ConversationsSettings())


class _FakeProvider(InMemoryBytesStorage):
    """A blob store holding ``existing``; it records each delete's state context and each delete it lands, and
    fails a delete of a path in ``fault_on`` as a store connection error."""

    def __init__(self, existing: set[str]) -> None:
        super().__init__(dict.fromkeys(existing, b""))
        self.deleted: list[str] = []
        self.fault_on: set[str] = set()
        self.contexts: list[StateContext | None] = []

    async def delete(self, path: str) -> None:
        self.contexts.append(current_state_context())
        if path in self.fault_on:
            raise RuntimeError("store connection error")
        await super().delete(path)
        self.deleted.append(path)


@pytest.fixture(autouse=True)
def referees(monkeypatch: pytest.MonkeyPatch) -> TemplateDeleteRefereeRegistry:
    return fresh_referees(monkeypatch)


def _install_provider(monkeypatch: pytest.MonkeyPatch, provider: _FakeProvider | None) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)


@pytest.fixture
def fixed_now(monkeypatch: pytest.MonkeyPatch):
    """Pin the reaper's ``time.time()`` so a due/not-due horizon is deterministic."""

    def _set(value: float) -> None:
        monkeypatch.setattr(media_reaper, "time", SimpleNamespace(time=lambda: value))

    return _set


async def test_reaps_expired_bound_blob_and_meta(store, lua_redis, monkeypatch, fixed_now):
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("due"), media_blob("live")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-1", expiry_at=1000.0)
    await put_media_meta(store, "live", pending=False, bound_record_id="msg-2", expiry_at=9000.0)

    reaped = await media_reaper.reap_expired_media_once()

    assert reaped == 1
    assert provider.deleted == [media_blob("due")]
    assert await store.get("due") is None
    assert await store.score("due") is None
    # The not-yet-due member is untouched: blob, hash and expiry member all survive.
    assert media_blob("live") in provider.items
    assert await store.get("live") is not None
    assert await store.score("live") == 9000.0


async def test_reaps_expired_bound_when_meta_hash_already_gone(store, lua_redis, monkeypatch, fixed_now):
    # The member alone names the blob — a hash already gone (a re-driven crash) still reclaims the blob.
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("due")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-1", expiry_at=1000.0)
    await lua_redis.delete(store.meta_key("due"))  # simulate the hash gone but the member remaining

    reaped = await media_reaper.reap_expired_media_once()

    assert reaped == 1
    assert provider.deleted == [media_blob("due")]
    assert await store.score("due") is None


async def test_media_reaper_reaps_abandoned_pending(store, lua_redis, monkeypatch, fixed_now):
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("abandoned"), media_blob("fresh")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "abandoned", pending=True, bound_record_id=None, expiry_at=1000.0)
    await put_media_meta(store, "fresh", pending=True, bound_record_id=None, expiry_at=9000.0)

    reaped = await media_reaper.reap_expired_media_once()

    assert reaped == 1
    assert provider.deleted == [media_blob("abandoned")]
    assert await store.get("abandoned") is None
    # A pending upload still inside its window is untouched.
    assert await store.get("fresh") is not None
    assert media_blob("fresh") in provider.items


async def test_media_reaper_bound_rescored_survives_pending_horizon(store, lua_redis, monkeypatch, fixed_now):
    # A pending member re-scored to the record horizon by bind is NOT reaped at a pass past the OLD
    # pending horizon but before the record horizon — the re-score moved it out of the due window.
    provider = _FakeProvider({media_blob("rescored")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "rescored", pending=True, bound_record_id=None, expiry_at=3000.0)
    code = await store.bind(
        "rescored",
        record_id="msg-1",
        channel_id="web",
        participant_identity="sess-1",
        now=1500.0,
        expiry_at=5000.0,
        resolved=False,
    )
    assert code == 1

    fixed_now(4000.0)  # past the old pending horizon (3000), before the record horizon (5000)
    reaped = await media_reaper.reap_expired_media_once()

    assert reaped == 0
    assert provider.deleted == []
    assert await store.get("rescored") is not None
    assert await store.score("rescored") == 5000.0


async def test_media_reaper_crash_mid_delete_is_redriven(store, lua_redis, monkeypatch, fixed_now):
    # A member whose blob was already deleted (a crash after the blob delete): the provider raises
    # FileNotFoundError, the reaper maps it to proceed and completes the delete with no error.
    fixed_now(2000.0)
    provider = _FakeProvider(set())  # the blob is absent
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "half", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    reaped = await media_reaper.reap_expired_media_once()

    assert reaped == 1
    assert provider.deleted == []  # nothing to delete; the miss was mapped to proceed
    assert await store.get("half") is None
    assert await store.score("half") is None

    # A member whose hash was deleted but not yet ZREM'd is likewise re-driven off the bare member.
    await put_media_meta(store, "orphan", pending=False, bound_record_id="msg-2", expiry_at=1000.0)
    await lua_redis.delete(store.meta_key("orphan"))
    reaped = await media_reaper.reap_expired_media_once()
    assert reaped == 1
    assert await store.score("orphan") is None


async def test_reaper_maps_missing_blob_to_proceed(store, lua_redis, monkeypatch, fixed_now):
    # The record-first crash/upload-fault case: the hash + member exist but the blob was never
    # written. The provider raises FileNotFoundError; the reaper reclaims the record cleanly.
    fixed_now(2000.0)
    provider = _FakeProvider(set())
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "noblob", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    reaped = await media_reaper.reap_expired_media_once()

    assert reaped == 1
    assert await store.get("noblob") is None
    assert await store.score("noblob") is None


async def test_media_reaper_is_sole_deleter(store, lua_redis, monkeypatch, fixed_now):
    # No hash TTL and no put/bind delete: only a reaper pass removes the blob/meta/member.
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("kept"), media_blob("due")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "kept", pending=False, bound_record_id="msg-1", expiry_at=9000.0)

    # The meta hash carries no Redis TTL — the durable index is the enumerator, not a hash expiry.
    assert await lua_redis.pttl(store.meta_key("kept")) == -1

    # A pass over a surface with nothing due deletes nothing.
    assert await media_reaper.reap_expired_media_once() == 0
    assert await store.get("kept") is not None
    assert media_blob("kept") in provider.items

    # Only when a member is past its horizon does the reaper delete it.
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-2", expiry_at=1000.0)
    assert await media_reaper.reap_expired_media_once() == 1
    assert await store.get("due") is None
    assert await store.get("kept") is not None


async def test_media_reaper_per_member_fault_left_for_next_pass(store, lua_redis, monkeypatch, fixed_now):
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("bad"), media_blob("good")})
    provider.fault_on = {media_blob("bad")}
    _install_provider(monkeypatch, provider)
    events: list[tuple[str, dict]] = []
    hooks = SimpleNamespace(
        on_event=AsyncMock(side_effect=lambda *, topic, payload, about: events.append((topic, payload)))
    )
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: hooks)
    await put_media_meta(store, "bad", pending=False, bound_record_id="msg-1", expiry_at=1000.0)
    await put_media_meta(store, "good", pending=False, bound_record_id="msg-2", expiry_at=1000.0)

    reaped = await media_reaper.reap_expired_media_once()

    # The faulting member stays for the next pass; the other is still reaped (a defined retry).
    assert reaped == 1
    assert await store.get("bad") is not None
    assert await store.score("bad") == 1000.0
    assert await store.get("good") is None
    # The fault is evented, carrying only the media id.
    assert events == [(media_reaper.MEDIA_REAP_FAILED_EVENT_TOPIC, {"media_id": "bad"})]


async def test_reaper_store_fault_on_delete_leaves_member_for_next_pass(store, lua_redis, monkeypatch, fixed_now):
    # Branch (b): a NON-FileNotFoundError store fault keeps the member (hash + expiry member), a
    # subsequent pass retries; branch (a) FileNotFoundError proceeds to delete. Exact distinction.
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("stuck")})
    provider.fault_on = {media_blob("stuck")}
    _install_provider(monkeypatch, provider)
    hooks = SimpleNamespace(on_event=AsyncMock())
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: hooks)
    await put_media_meta(store, "stuck", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    assert await media_reaper.reap_expired_media_once() == 0
    assert await store.get("stuck") is not None
    assert await store.score("stuck") == 1000.0

    # The store fault clears; the next pass now maps the (still-present) blob delete to a success.
    provider.fault_on = set()
    assert await media_reaper.reap_expired_media_once() == 1
    assert await store.get("stuck") is None


async def test_a_blob_a_stored_object_names_is_kept_until_the_holder_is_removed(
    store, lua_redis, monkeypatch, fixed_now, referees, caplog
):
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("held")})
    _install_provider(monkeypatch, provider)
    events: list[tuple[str, dict]] = []
    hooks = SimpleNamespace(
        on_event=AsyncMock(side_effect=lambda *, topic, payload, about: events.append((topic, payload)))
    )
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: hooks)
    await put_media_meta(store, "held", pending=False, bound_record_id="msg-1", expiry_at=1000.0)
    held = {media_blob("held")}

    async def _referee() -> dict[str, list[ReferenceHolder]]:
        return {
            blob: [ReferenceHolder(kind="hook", tag="hooks", name="h", summary=f"hook 'h' names {blob!r} at condition")]
            for blob in held
        }

    referees.register(_referee)

    assert await media_reaper.reap_expired_media_once() == 0
    assert set(provider.items) == {media_blob("held")}
    assert await store.get("held") is not None
    assert await store.score("held") == 1000.0
    assert events == [(media_reaper.MEDIA_REAP_FAILED_EVENT_TOPIC, {"media_id": "held"})]
    # The reaper calls the template layer directly, so its log reads the typed refusal: the head and each holder.
    blob = media_blob("held")
    assert f"file {blob} cannot be deleted\nhook 'h' names '{blob}' at condition" in caplog.text

    held.clear()
    assert await media_reaper.reap_expired_media_once() == 1
    assert provider.deleted == [media_blob("held")]
    assert await store.get("held") is None


_SYSTEM_PASS_CONTEXT = StateContext(door=SYSTEM_DOOR.name, candidates=None, thread=None, actor=None)


@pytest.mark.parametrize("access_control", ["true", "false"])
async def test_a_pass_runs_under_the_system_door_with_no_subject_and_no_actor(
    store, lua_redis, monkeypatch, fixed_now, access_control
):
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", access_control)
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("due")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    assert await media_reaper.reap_expired_media_once() == 1

    assert provider.contexts == [_SYSTEM_PASS_CONTEXT]


class _IdentityProbeProvider(_FakeProvider):
    """Records, at each delete, the identity the pass runs as and its acting principal, its dispatch admitted."""

    def __init__(self, existing: set[str]) -> None:
        super().__init__(existing)
        self.seen: list[tuple[object, str | None]] = []

    async def delete(self, path: str) -> None:
        from tai42_contract.access_control import acting_principal

        from tai42_skeleton.authz.execution import authorize_execution_tool_call
        from tai42_skeleton.authz.execution_identity import get_execution_identity

        identity = get_execution_identity()
        assert identity is not None
        await authorize_execution_tool_call(identity, "probe", {}, tools=None, preset_manager=None)
        self.seen.append((identity, acting_principal()))
        await super().delete(path)


@pytest.mark.parametrize("access_control", [True, False])
@pytest.mark.parametrize("dispatch", ["operation", "capability"])
async def test_a_pass_runs_as_the_internal_principal_whose_dispatch_every_check_admits(
    store, lua_redis, monkeypatch, fixed_now, access_control, dispatch
):
    from tai42_skeleton.authz import execution as execution_module
    from tai42_skeleton.authz.execution_identity import get_execution_identity
    from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL

    set_execution_gate(monkeypatch, enable=access_control)
    # The dispatch resolves to an operation (the full edge decision) or to a capability tool (the
    # liveness question); the internal principal is admitted on both without a store read.
    resolved = SimpleNamespace(operation=object(), calls=[{}]) if dispatch == "operation" else None

    async def resolve(*_args: object, **_kwargs: object) -> SimpleNamespace | None:
        return resolved

    monkeypatch.setattr(execution_module, "resolve_dispatch", resolve)
    fixed_now(2000.0)
    provider = _IdentityProbeProvider({media_blob("due")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    assert await media_reaper.reap_expired_media_once() == 1

    assert provider.seen == [(INTERNAL_PRINCIPAL, None)]
    assert provider.contexts == [_SYSTEM_PASS_CONTEXT]
    assert get_execution_identity() is None


async def test_a_pass_after_a_rebuild_deposits_a_system_door_the_new_generation_declares(
    store, lua_redis, monkeypatch, fixed_now
):
    # A build fills a fresh door generation from its declaring step; the pass's door is in it.
    door_registry.begin_staging()
    declare_core_doors()
    door_registry.commit_staging()
    fixed_now(2000.0)
    provider = _FakeProvider({media_blob("due")})
    _install_provider(monkeypatch, provider)
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    assert await media_reaper.reap_expired_media_once() == 1

    assert provider.contexts == [_SYSTEM_PASS_CONTEXT]
    assert lookup_door(SYSTEM_DOOR.name) == SYSTEM_DOOR


async def test_reaps_an_expired_blob_while_a_text_is_held_where_no_records_store_was_chosen(
    store, lua_redis, monkeypatch, fixed_now, referees
):
    fixed_now(2000.0)
    monkeypatch.setattr(ownership_module, "component_store_configured", lambda _component: False)
    monkeypatch.setattr(ownership_module, "_choice", None)
    ownership_module.choose_stored_file_store(workers=2, execution_backend=False)
    provider = _FakeProvider({media_blob("due")})
    _install_provider(monkeypatch, provider)
    referees.register(hook_referee)
    await put_media_meta(store, "due", pending=False, bound_record_id="msg-1", expiry_at=1000.0)

    assert await media_reaper.reap_expired_media_once() == 1
    assert provider.deleted == [media_blob("due")]


async def test_media_reaper_scan_fault_propagates(store, lua_redis, monkeypatch, fixed_now):
    # A whole-scan fault (the index read itself) is NOT swallowed — it propagates out of the pass.
    fixed_now(2000.0)
    _install_provider(monkeypatch, _FakeProvider(set()))

    async def _boom(self, now, *, limit=500):
        raise RuntimeError("zrangebyscore failed")

    monkeypatch.setattr(InboundMediaMetaStore, "due_expiry_ids", _boom)
    with pytest.raises(RuntimeError, match="zrangebyscore failed"):
        await media_reaper.reap_expired_media_once()


async def test_media_reaper_noop_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    # No conversations store (no redis) → a no-op, no raise, no provider consulted.
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    provider = _FakeProvider({"inbound-media/x"})
    _install_provider(monkeypatch, provider)
    assert await media_reaper.reap_expired_media_once() == 0
    assert provider.deleted == []


async def test_media_reaper_noop_when_no_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    # A configured store but no blob provider registered → a no-op, no raise.
    _install_provider(monkeypatch, None)
    assert await media_reaper.reap_expired_media_once() == 0


async def test_media_reaper_dead_task_marks_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    # The reaper registers the SAME _on_perpetual_task_done seam as the other perpetual tasks, so a
    # death (here a normal return) marks readiness named by its task and requests a graceful exit.
    from typing import Any, cast

    from tai42_skeleton.app.lifecycle.mixin import TaiMCPLifecycleMixin

    from .._fakes.bus import FakeBus

    class _M(TaiMCPLifecycleMixin):
        def _mcp_tools(self, config, tools):  # pragma: no cover - unused here
            self._mcp_bound_tools[config.title] = set()

    m = _M()
    bus = FakeBus()
    m._bus = cast("Any", bus)

    async def _returns_immediately() -> None:
        return None

    monkeypatch.setattr(media_reaper, "run_media_reaper_loop", _returns_immediately)
    m._spawn_media_reaper()
    task = m._media_reaper_task
    assert task is not None
    await task
    await asyncio.sleep(0)  # let the done-callback run

    assert m._dead_perpetual_task == ("tai-media-retention-reaper", "returned")
    assert bus.exit_requests == ["perpetual task tai-media-retention-reaper returned"]


# -- a conversion's result lives as long as its file -----------------------------------------------

_FILE = "f" * 43
_RESULT = "r" * 43
_FILE_HORIZON = 10_000.0
_PENDING_TTL = 600


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Clock]:
    """The time every module reads, with the platform's claiming kinds registered and a pending upload's life set."""
    monkeypatch.setenv("MEDIA_INGEST_PENDING_TTL_SECONDS", str(_PENDING_TTL))
    media_retention_settings.cache_clear()
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    now = _Clock()
    monkeypatch.setattr(time, "time", now)
    yield now
    media_retention_settings.cache_clear()


async def _reap(clock: _Clock, *, at: float) -> int:
    clock.now = at
    return await media_reaper.reap_expired_media_once()


async def _stored_file(store: InboundMediaMetaStore) -> None:
    await put_media_meta(store, _FILE, pending=False, bound_record_id="msg-1", expiry_at=_FILE_HORIZON)


async def _claimed_result(store: InboundMediaMetaStore, media_id: str = _RESULT) -> None:
    """A result stored as the pending upload of the identity its tool ran under, claimed for the file."""
    await store.put(
        media_id,
        mime="text/plain",
        size=4,
        sha256="abc",
        filename="document.txt",
        kind=MediaKind.DOCUMENT,
        storage_path=media_blob(media_id),
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + _PENDING_TTL,
        owner_principal="alice",
    )
    claimed = await claim_media(media_id, kind=CONVERSION_MEDIA_KIND, record_id=_FILE, principal="alice")
    assert claimed is MediaClaimed.MADE


async def _write_result(store: InboundMediaMetaStore, media_id: str = _RESULT) -> OutcomeWrite:
    outcome = ConversionOutcome(tool="reader", at=datetime(2026, 5, 1, tzinfo=UTC), media_id=media_id)
    return await store.write_outcome(_FILE, to_format="text/plain", outcome=outcome)


async def _settle_result() -> None:
    await settle_media_claim(_RESULT, kind=CONVERSION_MEDIA_KIND, record_id=_FILE)


async def _converted_file(store: InboundMediaMetaStore) -> None:
    await _stored_file(store)
    await _claimed_result(store)
    assert await _write_result(store) is OutcomeWrite.WRITTEN
    await _settle_result()


async def _is_served(media_id: str) -> bool:
    try:
        await load_served_media(media_id, max_bytes=None)
    except MediaNotFoundError:
        return False
    return True


async def test_a_result_has_no_horizon_and_stays_while_its_file_is_kept(store, monkeypatch, clock):
    _install_provider(monkeypatch, _FakeProvider({media_blob(_FILE), media_blob(_RESULT)}))
    await _converted_file(store)
    assert await store.score(_RESULT) is None

    # The file is kept past its first horizon: its message is bound again, to a later one.
    clock.now = _FILE_HORIZON - 1
    bound = await store.bind(
        _FILE,
        record_id="msg-1",
        channel_id="web",
        participant_identity="sess-1",
        now=clock.now,
        expiry_at=_FILE_HORIZON * 3,
        resolved=False,
    )
    assert bound == 0

    assert await _reap(clock, at=_FILE_HORIZON * 2) == 0
    assert await _is_served(_RESULT)


async def test_a_result_is_let_go_before_its_file_goes_made_due_after_it_and_deleted(store, monkeypatch, clock):
    let_go_at_the_delete: list[tuple[str, bool]] = []

    class _Observed(_FakeProvider):
        async def delete(self, path: str) -> None:
            result = await store.get(_RESULT)
            assert result is not None
            let_go_at_the_delete.append((path, result.let_go))
            await super().delete(path)

    provider = _Observed({media_blob(_FILE), media_blob(_RESULT)})
    _install_provider(monkeypatch, provider)
    await _converted_file(store)

    due = _FILE_HORIZON + 1
    assert await _reap(clock, at=due) == 1
    assert let_go_at_the_delete == [(media_blob(_FILE), True)]
    assert await store.get(_FILE) is None
    assert await store.score(_RESULT) == due

    assert await _reap(clock, at=due) == 1
    assert provider.deleted == [media_blob(_FILE), media_blob(_RESULT)]
    assert await store.get(_RESULT) is None
    assert await store.score(_RESULT) is None


async def test_a_result_written_while_its_file_is_being_deleted_goes_with_it(store, monkeypatch, clock):
    class _ConvertedMeanwhile(_FakeProvider):
        meanwhile: Callable[[], Awaitable[None]] | None = None

        async def delete(self, path: str) -> None:
            if self.meanwhile is not None:
                run, self.meanwhile = self.meanwhile, None
                await run()
            await super().delete(path)

    provider = _ConvertedMeanwhile({media_blob(_FILE), media_blob(_RESULT)})
    _install_provider(monkeypatch, provider)
    await _stored_file(store)

    async def convert() -> None:
        await _claimed_result(store)
        assert await _write_result(store) is OutcomeWrite.WRITTEN
        await _settle_result()

    provider.meanwhile = convert

    due = _FILE_HORIZON + 1
    assert await _reap(clock, at=due) == 1
    assert await _reap(clock, at=due) == 1
    assert provider.items == {}
    assert await store.get(_RESULT) is None


async def test_a_file_whose_delete_fails_keeps_its_results_still_served(store, monkeypatch, clock):
    provider = _FakeProvider({media_blob(_FILE), media_blob(_RESULT)})
    provider.fault_on = {media_blob(_FILE)}
    _install_provider(monkeypatch, provider)
    hooks = SimpleNamespace(on_event=AsyncMock())
    monkeypatch.setattr("tai42_skeleton.hooks.manager_reach._hooks_manager_reader", lambda: hooks)
    await _converted_file(store)

    due = _FILE_HORIZON + 1
    assert await _reap(clock, at=due) == 0
    assert await _is_served(_RESULT)

    # The file is kept by a later bind; at the mark's horizon it is asked, still names the result, and keeps it.
    await store.bind(
        _FILE,
        record_id="msg-1",
        channel_id="web",
        participant_identity="sess-1",
        now=_FILE_HORIZON - 1,
        expiry_at=_FILE_HORIZON * 3,
        resolved=False,
    )
    assert await _reap(clock, at=due + _PENDING_TTL + 1) == 0
    result = await store.get(_RESULT)
    assert result is not None
    assert result.let_go is False
    assert await store.score(_RESULT) is None
    assert await _is_served(_RESULT)


@pytest.mark.parametrize("lost_to", ["another place's result", "the file gone"])
async def test_a_result_that_no_outcome_names_is_never_served_and_goes_when_a_pending_upload_s_time_is_over(
    store, monkeypatch, clock, lost_to
):
    provider = _FakeProvider({media_blob(_RESULT)})
    _install_provider(monkeypatch, provider)
    if lost_to == "another place's result":
        await _stored_file(store)
        assert await _write_result(store, "w" * 43) is OutcomeWrite.WRITTEN
        found = OutcomeWrite.RESULT_STANDS
    else:
        found = OutcomeWrite.FILE_GONE
    await _claimed_result(store)
    assert await _write_result(store) is found
    await drop_media_claim(_RESULT, kind=CONVERSION_MEDIA_KIND, record_id=_FILE)

    assert not await _is_served(_RESULT)
    assert await _reap(clock, at=1000.0 + _PENDING_TTL - 1) == 0
    assert await _reap(clock, at=1000.0 + _PENDING_TTL + 1) == 1
    assert provider.deleted == [media_blob(_RESULT)]


async def test_a_worker_lost_before_the_outcome_leaves_a_result_that_is_deleted(store, monkeypatch, clock):
    provider = _FakeProvider({media_blob(_FILE), media_blob(_RESULT)})
    _install_provider(monkeypatch, provider)
    await _stored_file(store)
    await _claimed_result(store)

    assert not await _is_served(_RESULT)
    assert await _reap(clock, at=1000.0 + _PENDING_TTL + 1) == 1
    assert provider.deleted == [media_blob(_RESULT)]
    assert await store.get(_FILE) is not None


async def test_a_worker_lost_after_the_outcome_leaves_a_result_settled_to_the_file_and_kept(store, monkeypatch, clock):
    provider = _FakeProvider({media_blob(_FILE), media_blob(_RESULT)})
    _install_provider(monkeypatch, provider)
    await _stored_file(store)
    await _claimed_result(store)
    await _write_result(store)

    assert await _reap(clock, at=1000.0 + _PENDING_TTL + 1) == 0
    result = await store.get(_RESULT)
    assert result is not None
    assert (result.pending, result.bound_record_kind, result.bound_record_id) == (False, CONVERSION_MEDIA_KIND, _FILE)
    assert await store.score(_RESULT) is None
    assert await _is_served(_RESULT)
