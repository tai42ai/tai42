"""Use keeps a connection alive: a record served without a write gets its session end moved to a life from the
use, by putting back the SAME sealed blob through the compare-and-set — never re-encrypting, so no other
writer loses its compare-and-set."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.client import TokenResponse
from tai42_skeleton.connectors.runtime.refresh import serve_record

from .conftest import (
    CID,
    install,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)
from .credential_path import SealedStore

pytestmark = pytest.mark.usefixtures("fresh_refresh_owner", "fresh_connectors")


_LIFE = timedelta(days=180)
_LIVES = [timedelta(hours=1), timedelta(hours=24), _LIFE]


def _descriptors() -> list[ConnectorDescriptor]:
    return [make_oauth_descriptor(), make_form_stdio_descriptor()]


class _Wiring:
    def __init__(self) -> None:
        self.store: SealedStore | None = None
        self.now = datetime.now(UTC)

    def holds(self, record: ConnectionRecord, *, ends_in: timedelta | None = _LIFE) -> SealedStore:
        """The store holding ``record``, its session expiry ``ends_in`` from now."""
        self.store = SealedStore(record)
        self.store.session_expires_at = None if ends_in is None else self.now + ends_in
        return self.store

    def declare(self, life: timedelta) -> None:
        """The connector declares ``life`` for its sessions."""
        install(*(made.model_copy(update={"session_ttl": life}) for made in _descriptors()))

    def lapsed(self) -> bool:
        assert self.store is not None
        end = self.store.session_expires_at
        return end is not None and end <= self.now


@pytest.fixture
def wiring(monkeypatch: pytest.MonkeyPatch, vendor_app) -> _Wiring:
    w = _Wiring()
    install(*_descriptors())

    async def _load(connection_id, *, durable=False):
        assert w.store is not None
        return w.store.record(), w.store.connection()

    @asynccontextmanager
    async def _lock(connection_id):
        yield

    async def _none(cid):
        return None

    async def _false(cid):
        return False

    monkeypatch.setattr(refresh_mod, "load_as_stored", _load)
    monkeypatch.setattr(refresh_mod, "connection_lock", _lock)
    monkeypatch.setattr(refresh_mod, "token_store", lambda: w.store)
    monkeypatch.setattr(refresh_mod, "session_end", lambda life: w.now + life)
    monkeypatch.setattr(refresh_mod, "refresh_cooldown_active", _false)
    monkeypatch.setattr(refresh_mod, "open_refresh_cooldown", _none)
    monkeypatch.setattr(refresh_mod, "clear_refresh_cooldown", _none)
    return w


def _oauth(*, refresh: bool = True, expires_in: int | None = 3600) -> ConnectionRecord:
    record = make_oauth_record(expires_in_seconds=expires_in or 3600)
    record.refresh_token = SecretStr("refresh-tok") if refresh else None
    if expires_in is None:
        record.access_token_expires_at = None
    return record


@pytest.mark.parametrize("kind", ["no-auth", "no-refresh-token", "long-lived"])
async def test_a_use_puts_the_same_blob_back_with_an_end_a_life_from_it(wiring: _Wiring, kind: str):
    if kind == "no-auth":
        record = make_form_record()
    elif kind == "no-refresh-token":
        record = _oauth(refresh=False, expires_in=None)
    else:
        record = _oauth(expires_in=30 * 24 * 3600)
    store = wiring.holds(record, ends_in=_LIFE - timedelta(days=1))
    original = store.blob
    await serve_record(CID)
    ((kept, expected),) = store.puts
    # The same sealed blob, byte for byte, as both the value and the compare-and-set handle.
    assert kept.blob == expected == store.blob == original
    assert kept.session_expires_at == wiring.now + _LIFE


async def test_a_record_with_no_expiry_gets_one(wiring: _Wiring):
    store = wiring.holds(make_form_record(), ends_in=None)
    await serve_record(CID)
    assert store.session_expires_at == wiring.now + _LIFE


async def test_the_read_only_mode_never_writes(wiring: _Wiring):
    store = wiring.holds(_oauth(), ends_in=timedelta(days=1))
    assert await serve_record(CID, allow_refresh=False) is not None
    store_noauth = wiring.holds(make_form_record(), ends_in=timedelta(days=1))
    await serve_record(CID, allow_refresh=False)
    assert store.puts == []
    assert store_noauth.puts == []


async def _use_every(wiring: _Wiring, step: timedelta, *, during: timedelta) -> None:
    """Use the connection every ``step`` for ``during``; it never lapses."""
    until = wiring.now + during
    while wiring.now < until:
        assert not wiring.lapsed()
        assert await serve_record(CID) is not None
        wiring.now += step


@pytest.mark.parametrize("life", _LIVES)
async def test_a_day_of_use_every_five_minutes_writes_every_use(wiring: _Wiring, life: timedelta):
    wiring.declare(life)
    store = wiring.holds(make_form_record(), ends_in=life)
    await _use_every(wiring, timedelta(minutes=5), during=timedelta(days=1))
    assert store.writes == 288


@pytest.mark.parametrize("life", _LIVES)
async def test_a_connection_lasts_its_whole_life_from_its_last_use(wiring: _Wiring, life: timedelta):
    wiring.declare(life)
    wiring.holds(make_form_record(), ends_in=life)
    wiring.now += life / 4 - timedelta(minutes=1)
    assert await serve_record(CID) is not None
    used = wiring.now
    wiring.now = used + life
    assert wiring.lapsed()
    wiring.now = used + life - timedelta(seconds=1)
    assert not wiring.lapsed()
    assert await serve_record(CID) is not None


async def test_a_connection_used_once_in_the_afternoon_is_served_the_next_morning(wiring: _Wiring):
    life = timedelta(hours=24)
    wiring.declare(life)
    wiring.now = datetime(2030, 1, 1, 9, 0, tzinfo=UTC)
    wiring.holds(make_form_record(), ends_in=life)
    wiring.now = datetime(2030, 1, 1, 14, 0, tzinfo=UTC)
    assert await serve_record(CID) is not None
    wiring.now = datetime(2030, 1, 2, 14, 0, tzinfo=UTC)
    assert wiring.lapsed()
    wiring.now = datetime(2030, 1, 2, 9, 30, tzinfo=UTC)
    assert not wiring.lapsed()
    assert await serve_record(CID) is not None


@pytest.mark.parametrize("saved", [False, True], ids=["not saved between", "saved between"])
@pytest.mark.parametrize(
    ("life", "changed"),
    [(timedelta(hours=1), timedelta(days=30)), (timedelta(days=30), timedelta(hours=1))],
    ids=["raised", "lowered"],
)
async def test_a_connection_in_use_never_lapses_where_the_life_changes(
    wiring: _Wiring, life: timedelta, changed: timedelta, saved: bool
):
    wiring.declare(life)
    store = wiring.holds(make_form_record(), ends_in=life)
    await _use_every(wiring, timedelta(minutes=5), during=timedelta(minutes=20))
    wiring.declare(changed)
    if saved:
        store.session_expires_at = wiring.now + changed
    step = timedelta(minutes=5)
    await _use_every(wiring, step, during=timedelta(hours=3))
    last_use = wiring.now - step
    assert store.session_expires_at == last_use + changed


@pytest.mark.parametrize("life", [timedelta(hours=1), timedelta(days=30)], ids=["as it was", "raised"])
async def test_a_connection_in_use_outlives_a_write_that_fails(wiring: _Wiring, life: timedelta):
    """The use after one whose write failed moves the end, whatever life is declared."""
    wiring.declare(life)
    store = wiring.holds(make_form_record(), ends_in=timedelta(minutes=45))
    store.unreachable = True
    assert await serve_record(CID) is not None
    store.unreachable = False
    assert store.writes == 0
    await _use_every(wiring, timedelta(minutes=1), during=timedelta(hours=2))
    assert store.writes > 0


async def test_a_put_that_finds_the_blob_changed_raises_nothing(wiring: _Wiring, monkeypatch: pytest.MonkeyPatch):
    store = wiring.holds(_oauth(), ends_in=timedelta(days=1))
    record, loaded = store.record(), store.connection()

    async def _load(connection_id, *, durable=False):
        store.blob = b"changed-meanwhile"
        return record, loaded

    monkeypatch.setattr(refresh_mod, "load_as_stored", _load)
    auth = await serve_record(CID)
    assert auth is not None
    assert store.writes == 0


async def test_a_store_error_on_the_put_is_logged_and_the_credential_is_served(wiring: _Wiring, caplog):
    store = wiring.holds(_oauth(), ends_in=timedelta(days=1))
    store.unreachable = True
    with caplog.at_level(logging.WARNING, logger=refresh_mod.__name__):
        auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "access-tok"
    assert any("keep-alive write" in record.message for record in caplog.records)


async def test_a_refresh_that_loaded_before_a_keep_alive_still_commits_after_it(
    wiring: _Wiring, monkeypatch: pytest.MonkeyPatch
):
    store = wiring.holds(_oauth(expires_in=10))

    async def _refresh_while_a_peer_keeps_alive(**kwargs):
        # Another caller serves the record (a keep-alive) while this refresh is in flight.
        stored = replace(store.connection(), session_expires_at=wiring.now + timedelta(days=1))
        await refresh_mod._keep_alive(store.record(), stored)
        return TokenResponse(
            access_token="rotated-at",
            refresh_token="rotated-rt",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            granted_scopes=[],
            raw={},
        )

    monkeypatch.setattr(oauth_client, "refresh", _refresh_while_a_peer_keeps_alive)
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "rotated-at"
    stored = store.record()
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rotated-rt"
    assert len(store.puts) == 2  # the keep-alive, then the refresh's write-back — both committed
    assert store.writes == 2
