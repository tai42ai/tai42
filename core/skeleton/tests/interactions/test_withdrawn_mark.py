"""A session ask's withdrawn mark: written where no state of the ask is held, it refuses the ask's persist.

The mark and the persist each read under WATCH what the other writes, so whichever lands between the other's read and
its write aborts that write, and every order ends with the ask withdrawn or never persisted.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.interactions import InteractionRequest

from tai42_skeleton.interactions import withdrawal as withdrawal_module
from tai42_skeleton.interactions.store import AskWithdrawnError, InteractionStore
from tai42_skeleton.interactions.withdrawal import withdraw_session_ask

from .._interactions_store import configure_interactions_store
from ._continuation_support import async_req
from ._continuation_support import make_wired as _make_wired


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    w = _make_wired(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(withdrawal_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(withdrawal_module, "interactions_settings", lambda: w.settings)
    return w


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _session_ask(store: InteractionStore, iid: str, expiry_at: datetime) -> InteractionRequest:
    return async_req(store, iid=iid, expiry_at=expiry_at).model_copy(update={"session": "s-1"})


async def _persist(fake, store: InteractionStore, request: InteractionRequest, **kwargs) -> None:
    await store.add(fake, request, idle_ttl=100, **kwargs)


def _between(fake, read: str, landing: Callable[[], Awaitable[object]]) -> None:
    """Have ``landing`` land once, right after the first ``read`` a pipeline of ``fake`` makes under WATCH."""
    pipeline = fake.pipeline
    pending = [landing]

    def interleaved():
        pipe = pipeline()
        reads = getattr(pipe, read)

        async def then_landing(*args):
            found = await reads(*args)
            if pending:
                await pending.pop()()
            return found

        setattr(pipe, read, then_landing)
        return pipe

    fake.pipeline = interleaved


async def _nothing_persisted(fake, store: InteractionStore, request: InteractionRequest) -> None:
    assert await store.get_state(fake, request.interaction_id) is None
    assert await fake.zrangebyscore(store.open_key, 0, 2**63) == []
    assert await fake.zrangebyscore(store.pending_key, 0, 2**63) == []
    assert await fake.zrangebyscore(store.pending_expiry_key, 0, 2**63) == []
    assert await fake.exists(store.group_key(request.group_id), store.count_key(request.group_id)) == 0


async def test_a_mark_holds_the_cause_until_the_ask_s_expiry(fake_redis):
    store = InteractionStore("t:")
    expiry = datetime.now(UTC) + timedelta(seconds=60)

    assert await store.mark_withdrawn_before_persist(fake_redis, "a1", "stopped", until_ms=_ms(expiry)) is True

    assert await fake_redis.get(store.withdrawn_key("a1")) == "stopped"
    assert await store.withdrawn_mark(fake_redis, "a1") == "stopped"
    assert await store.withdrawn_mark(fake_redis, "a2") is None
    assert 0 < await fake_redis.pttl(store.withdrawn_key("a1")) <= 60_000


async def test_no_mark_is_written_where_the_ask_is_held_or_its_expiry_passed(fake_redis):
    store = InteractionStore("t:")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    await _persist(fake_redis, store, _session_ask(store, "held", expiry))

    assert await store.mark_withdrawn_before_persist(fake_redis, "held", "stopped", until_ms=_ms(expiry)) is False
    past = _ms(datetime.now(UTC) - timedelta(seconds=1))
    assert await store.mark_withdrawn_before_persist(fake_redis, "lapsed", "stopped", until_ms=past) is False

    assert await fake_redis.exists(store.withdrawn_key("held"), store.withdrawn_key("lapsed")) == 0


async def test_a_session_ask_s_persist_under_its_mark_is_refused_and_writes_nothing(fake_redis):
    store = InteractionStore("t:")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = _session_ask(store, "a1", expiry)
    await store.mark_withdrawn_before_persist(fake_redis, "a1", "stopped", until_ms=_ms(expiry))

    with pytest.raises(AskWithdrawnError, match=r"^ask 'a1' was withdrawn \(stopped\) before it was persisted$"):
        await _persist(fake_redis, store, request)

    await _nothing_persisted(fake_redis, store, request)


async def test_a_refused_persist_releases_the_open_slot_it_reserved(fake_redis):
    store = InteractionStore("t:")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = _session_ask(store, "a1", expiry)
    await store.mark_withdrawn_before_persist(fake_redis, "a1", "stopped", until_ms=_ms(expiry))
    assert await store.reserve_open_slot(fake_redis, request, 1) is True

    with pytest.raises(AskWithdrawnError):
        await _persist(fake_redis, store, request, open_member_reserved=True)

    await _nothing_persisted(fake_redis, store, request)
    assert await store.reserve_open_slot(fake_redis, _session_ask(store, "a2", expiry), 1) is True


async def test_a_refused_park_of_a_dead_run_releases_the_open_slot_it_reserved(fake_redis):
    from tai42_contract.interactions import ParkRunTakenDownError

    store = InteractionStore("t:")
    await fake_redis.set(store.run_killed_key("rd-dead"), "cancelled")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = async_req(store, iid="p1", expiry_at=expiry)
    assert await store.reserve_open_slot(fake_redis, request, 1) is True

    with pytest.raises(ParkRunTakenDownError):
        await _persist(fake_redis, store, request, open_member_reserved=True, run_delivery_id="rd-dead")

    assert await fake_redis.zrangebyscore(store.open_key, 0, 2**63) == []


async def test_an_ask_of_no_session_persists_under_a_mark_of_its_id(fake_redis):
    store = InteractionStore("t:")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    await store.mark_withdrawn_before_persist(fake_redis, "a1", "stopped", until_ms=_ms(expiry))

    await _persist(fake_redis, store, async_req(store, iid="a1", expiry_at=expiry))

    state = await store.get_state(fake_redis, "a1")
    assert state is not None
    assert state.status == "pending"


async def test_a_persist_landing_between_the_close_s_read_and_its_mark_is_withdrawn_by_the_close(wired):
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = _session_ask(wired.store, "a1", expiry)
    _between(wired.fake, "exists", lambda: _persist(wired.fake, wired.store, request))

    assert await withdraw_session_ask("a1", "stopped", expiry_at=expiry) is True

    assert await wired.fake.exists(wired.store.withdrawn_key("a1")) == 0
    state = await wired.store.get_state(wired.fake, "a1")
    assert state is not None
    assert (state.status, state.withdrawn_cause) == ("withdrawn", "stopped")


async def test_a_mark_landing_between_the_persist_s_read_and_its_write_refuses_the_persist(fake_redis):
    store = InteractionStore("t:")
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = _session_ask(store, "a1", expiry)
    _between(
        fake_redis,
        "get",
        lambda: store.mark_withdrawn_before_persist(fake_redis, "a1", "stopped", until_ms=_ms(expiry)),
    )

    with pytest.raises(AskWithdrawnError, match=r"\(stopped\)"):
        await _persist(fake_redis, store, request)

    await _nothing_persisted(fake_redis, store, request)
    assert await fake_redis.get(store.withdrawn_key("a1")) == "stopped"


async def test_a_close_that_finds_no_ask_marks_it_so_its_persist_is_refused(wired):
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = _session_ask(wired.store, "a1", expiry)

    assert await withdraw_session_ask("a1", "stopped", expiry_at=expiry) is True
    assert await withdraw_session_ask("a1", "stopped", expiry_at=expiry) is True

    with pytest.raises(AskWithdrawnError):
        await _persist(wired.fake, wired.store, request)
    await _nothing_persisted(wired.fake, wired.store, request)


async def test_a_close_past_the_ask_s_expiry_that_finds_no_ask_writes_nothing(wired):
    expiry = datetime.now(UTC) - timedelta(seconds=1)

    assert await withdraw_session_ask("a1", "stopped", expiry_at=expiry) is False

    assert await wired.fake.exists(wired.store.withdrawn_key("a1")) == 0
