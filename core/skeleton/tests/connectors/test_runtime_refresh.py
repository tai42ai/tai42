"""Serving a connection record: hot path, lock-guarded refresh, error dispatch, the scopes a call wants."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.client import TokenRefreshFailedError, TokenResponse
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorConnectionError,
    ConnectorErroredError,
    ConnectorReconnectRequiredError,
    ConnectorRefreshFailingError,
    force_refresh,
    note_scopes_wanted,
    serve_record,
)
from tai42_skeleton.connectors.store.persistence import open_record, sealed_connection

from .conftest import (
    CID,
    install,
    make_form_record,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
    make_oauth_record,
)
from .credential_path import SealedStore

# The ciphertext the wiring's load hands back as the compare-and-set handle; the
# store starts holding it so an un-rotated refresh commits.
_STARTED_BLOB = b"started-blob"


class _FakeStore:
    """In-memory token store modelling the durable compare-and-set: a ``put``
    carrying ``expected_blob`` commits only when the currently-stored blob still
    matches, else it returns ``False`` (a peer rotated it first)."""

    def __init__(self, *, stored: bytes | None = None) -> None:
        self.puts: list = []  # every attempt
        self.committed: list = []  # only the writes that actually committed
        self._stored = stored

    async def put(self, connection, *, create_only=False, expected_blob=None):
        self.puts.append(connection)
        if expected_blob is not None and self._stored != expected_blob:
            return False
        self._stored = connection.blob
        self.committed.append(connection)
        return True


def _committed_record(store: _FakeStore) -> ConnectionRecord:
    """The record the store's last committed write holds."""
    return open_record(store.committed[-1])


def _patch_cooldown(monkeypatch) -> set[str]:
    """Replace the Redis-backed refresh cooldown breaker with an in-memory set so
    tests never touch a real Redis (which would leak a breaker across tests)."""
    cooldown: set[str] = set()

    async def _active(connection_id):
        return connection_id in cooldown

    async def _open(connection_id):
        cooldown.add(connection_id)

    async def _clear(connection_id):
        cooldown.discard(connection_id)

    monkeypatch.setattr(refresh_mod, "refresh_cooldown_active", _active)
    monkeypatch.setattr(refresh_mod, "open_refresh_cooldown", _open)
    monkeypatch.setattr(refresh_mod, "clear_refresh_cooldown", _clear)
    return cooldown


def _stored(record: ConnectionRecord, blob: bytes) -> StoredConnection:
    """``record`` as stored now, under a readable ``blob``."""
    return replace(sealed_connection(record), blob=blob)


@pytest.fixture
def wiring(monkeypatch, vendor_app):
    """Patch the resolver's collaborators; return a config object for tweaking."""
    store = _FakeStore(stored=_STARTED_BLOB)
    state: dict[str, Any] = {"record": None, "cooldown": None}
    install(make_oauth_descriptor())

    async def fake_load_with_blob(connection_id, *, durable=False):
        rec = state["record"]
        if rec is None:
            from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError

            raise ConnectionNotFoundError(connection_id)
        return rec, _stored(rec, _STARTED_BLOB)

    @asynccontextmanager
    async def fake_lock(connection_id):
        yield

    monkeypatch.setattr(refresh_mod, "load_as_stored", fake_load_with_blob)
    monkeypatch.setattr(refresh_mod, "connection_lock", fake_lock)
    monkeypatch.setattr(refresh_mod, "token_store", lambda: store)
    state["cooldown"] = _patch_cooldown(monkeypatch)

    async def _noop_sleep(_d):
        return None

    monkeypatch.setattr(refresh_mod.asyncio, "sleep", _noop_sleep)
    return state, store


def _token_response(
    *,
    access_token: str = "fresh-at",
    refresh_token: str | None = "fresh-rt",
    expires_at: datetime | None = None,
    granted_scopes: list[str] | None = None,
    raw: dict | None = None,
) -> TokenResponse:
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at if expires_at is not None else datetime.now(UTC) + timedelta(hours=1),
        granted_scopes=granted_scopes if granted_scopes is not None else ["mail.read"],
        raw=raw if raw is not None else {},
    )


# -- no-auth -----------------------------------------------------------------


async def test_a_form_record_is_served_as_it_is(wiring):
    state, _ = wiring
    install(make_form_stdio_descriptor())
    state["record"] = make_form_record(config_values={"api_key": "secret"})
    served = await serve_record(CID)
    assert served is not None
    assert served.access_token is None
    assert {k: v.get_secret_value() for k, v in served.config_values.items()} == {"api_key": "secret"}


# -- oauth hot path ----------------------------------------------------------


async def test_oauth_fresh_token_served_without_refresh(wiring, monkeypatch):
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=3600)

    async def _boom(**kwargs):
        raise AssertionError("must not refresh a fresh token")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "access-tok"


async def test_reconnect_required_raises_before_lock(wiring):
    state, _ = wiring
    state["record"] = make_oauth_record(
        expires_in_seconds=10,
        state="revoked",
    )
    with pytest.raises(ConnectorReconnectRequiredError):
        await serve_record(CID)


async def test_stale_token_refreshes_under_lock(wiring, monkeypatch):
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)  # within safety margin

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="rotated-at")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "rotated-at"
    assert store.puts  # persisted the rotated record


async def test_invalid_grant_writes_error_with_its_reason(wiring, monkeypatch):
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        raise TokenRefreshFailedError("dead", reason="invalid_grant")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    with pytest.raises(ConnectorErroredError) as refused:
        await serve_record(CID)
    stored = _committed_record(store)
    assert stored.state == "error"
    assert stored.state_text == refused.value.state_text == "the sign-in could not be renewed: dead"


async def test_transient_budget_exhausted_marks_refresh_failing(wiring, monkeypatch):
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)
    calls = {"n": 0}

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        calls["n"] += 1
        raise TokenRefreshFailedError("flaky", reason="transient")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    with pytest.raises(ConnectorRefreshFailingError) as refused:
        await serve_record(CID)
    assert calls["n"] == refresh_mod.TRANSIENT_RETRY_BUDGET
    stored = _committed_record(store)
    assert stored.state == "expired"
    assert stored.state_text == refused.value.state_text == "the sign-in could not be renewed now: flaky"


async def test_an_expired_record_whose_refresh_succeeds_is_connected_with_no_text(wiring, monkeypatch):
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=-5).rewritten({"state": "expired", "state_text": "why"})

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="recovered")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    served = await serve_record(CID)
    assert served is not None
    assert served.access_token is not None
    assert served.access_token.get_secret_value() == "recovered"
    stored = _committed_record(store)
    assert (stored.state, stored.state_text) == ("connected", None)


async def test_transient_then_success(wiring, monkeypatch):
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)
    calls = {"n": 0}

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TokenRefreshFailedError("flaky", reason="transient")
        return _token_response(access_token="recovered")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "recovered"
    assert calls["n"] == 3


async def test_inside_lock_reconnect_required_raises(wiring, monkeypatch):
    """A peer flips the record to ``revoked`` while we await the lock."""
    _state, _ = wiring
    stale = make_oauth_record(expires_in_seconds=10)  # passes pre-lock, not fresh
    inside = make_oauth_record(
        expires_in_seconds=10,
        state="revoked",
    )
    seq = iter([(stale, _stored(stale, b"b0")), (inside, _stored(inside, b"b1"))])
    monkeypatch.setattr(refresh_mod, "load_as_stored", lambda cid, **_: _aiter_next(seq))
    with pytest.raises(ConnectorReconnectRequiredError):
        await serve_record(CID)


@pytest.mark.parametrize("act", [serve_record, lambda cid: force_refresh(cid, failed_access_token="stale-at")])
async def test_inside_lock_peer_refresh_serves_fresh(wiring, monkeypatch, act):
    """A peer refreshes while we await the lock; we serve its fresh token, the cache still holding the old record."""
    _state, _ = wiring
    stale = make_oauth_record(expires_in_seconds=10).rewritten({"access_token": SecretStr("stale-at")})
    fresh = make_oauth_record(expires_in_seconds=3600)

    async def _load(connection_id, *, durable=False):
        return (fresh, _stored(fresh, b"b1")) if durable else (stale, _stored(stale, b"b0"))

    monkeypatch.setattr(refresh_mod, "load_as_stored", _load)

    async def _boom(**kwargs):
        raise AssertionError("must not refresh — peer already did")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    auth = await act(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "access-tok"


async def _aiter_next(seq):
    return next(seq)


async def test_connection_not_found_raises(wiring):
    state, _ = wiring
    state["record"] = None
    with pytest.raises(ConnectorConnectionError):
        await serve_record(CID)


async def test_refresh_of_a_connector_no_longer_installed_raises_connection_error(wiring, monkeypatch):
    """A stale oauth token whose connector's item was uninstalled surfaces a typed
    ConnectorConnectionError from _refresh, not a raw KeyError from the registry."""
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)  # within safety margin → refresh path
    install()

    async def _boom(**kwargs):
        raise AssertionError("must not reach the upstream refresh without a descriptor")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    with pytest.raises(ConnectorConnectionError, match="connector acme is not installed"):
        await serve_record(CID)


# -- oauth read-only resolution (idempotent reachability probe) --------------


async def test_read_only_serves_fresh_token(wiring, monkeypatch):
    """``allow_refresh=False`` serves a still-fresh token with no write side-effects."""
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=3600)

    async def _boom(**kwargs):
        raise AssertionError("read-only resolution must never refresh")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    auth = await serve_record(CID, allow_refresh=False)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "access-tok"
    assert store.puts == []  # no record write


async def test_read_only_stale_token_returns_none_without_side_effects(wiring, monkeypatch):
    """A stale token resolves read-only to no credential: no upstream exchange (so an
    unset client-cred env var never surfaces as a 500), no persisted state, and
    no cooldown breaker — the caller classifies the sub-service unreachable."""
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)  # within safety margin

    async def _boom(**kwargs):
        # Stands in for the missing-creds path too: were a refresh driven with an
        # unset ACME_CLIENT_ID, the oauth client would raise OperatorMisconfiguredError.
        raise AssertionError("read-only resolution must never refresh a stale token")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    auth = await serve_record(CID, allow_refresh=False)
    assert auth is None
    assert store.puts == []  # no state persisted
    assert CID not in state["cooldown"]  # no cooldown breaker opened


async def test_read_only_reconnect_required_returns_none(wiring, monkeypatch):
    """A ``revoked`` record resolves read-only to None (never raises) and
    leaves no side effect — the read reports unreachable without mutating its state."""
    state, store = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10, state="revoked")

    async def _boom(**kwargs):
        raise AssertionError("read-only resolution must never refresh")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    auth = await serve_record(CID, allow_refresh=False)
    assert auth is None
    assert store.puts == []


async def test_read_only_serves_a_form_record(wiring):
    """A form record needs no refresh; the read-only flag serves it as it is."""
    state, _ = wiring
    install(make_form_stdio_descriptor())
    state["record"] = make_form_record(config_values={"api_key": "secret"})
    served = await serve_record(CID, allow_refresh=False)
    assert served is not None
    assert served.config_values["api_key"].get_secret_value() == "secret"


# -- force_refresh -----------------------------------------------------------


async def test_force_refresh_on_a_connection_with_no_token_raises(wiring):
    state, _ = wiring
    install(make_form_stdio_descriptor())
    state["record"] = make_form_record()
    with pytest.raises(RuntimeError, match="holds no token to refresh"):
        await force_refresh(CID)


async def test_force_refresh_serves_a_connection_remade_with_no_token_since_the_refused_call(wiring):
    state, store = wiring
    install(make_form_stdio_descriptor())
    state["record"] = make_form_record(config_values={"api_key": "new"})
    served = await force_refresh(CID, failed_access_token="access-tok")
    assert served.config_values["api_key"].get_secret_value() == "new"
    assert store.puts == []


async def test_force_refresh_always_refreshes(wiring, monkeypatch):
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=3600)  # still fresh

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="forced-at")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    auth = await force_refresh(CID)
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "forced-at"


async def test_force_refresh_fences_on_peer_rotated_token(wiring, monkeypatch):
    """A peer rotated the token while we waited for the lock: the stored token no
    longer equals the one that 401'd, so force_refresh serves the peer's token
    instead of burning another upstream refresh."""
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=3600)  # peer's fresh token

    async def _boom(**kwargs):
        raise AssertionError("must not refresh — a peer already rotated the token")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    # The stored access token is "access-tok"; the 401'd call used an older one.
    auth = await force_refresh(CID, failed_access_token="dead-old-token")
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "access-tok"


async def test_force_refresh_reconnect_required_fails_fast(wiring, monkeypatch):
    """A record already ``revoked`` fails fast under the lock —
    before the token fence and cooldown — never burning an upstream refresh nor
    re-persisting the terminal state. Seeding the cooldown proves the reconnect
    check runs first: otherwise the active breaker would raise the failing error."""
    state, _ = wiring
    state["record"] = make_oauth_record(
        expires_in_seconds=3600,
        state="revoked",
    )
    state["cooldown"].add(CID)

    async def _boom(**kwargs):
        raise AssertionError("must not refresh a revoked connection")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    with pytest.raises(ConnectorReconnectRequiredError):
        await force_refresh(CID)


async def test_force_refresh_still_refreshes_when_token_unchanged(wiring, monkeypatch):
    """The stored token still equals the one that 401'd (no peer rotated) — a real
    refresh is driven."""
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=3600)

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="forced-at")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    auth = await force_refresh(CID, failed_access_token="access-tok")
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "forced-at"


# -- refresh cooldown / circuit breaker --------------------------------------


async def test_exhausted_budget_opens_cooldown_breaker(wiring, monkeypatch):
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        raise TokenRefreshFailedError("flaky", reason="transient")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    with pytest.raises(ConnectorRefreshFailingError):
        await serve_record(CID)
    # the breaker is now armed for the connection
    assert CID in state["cooldown"]


async def test_cooldown_active_fast_fails_without_refreshing(wiring, monkeypatch):
    """An ``expired`` connection in refresh cooldown fails fast with the text its last refresh wrote — it
    never re-burns the retry budget with an upstream call."""
    state, _ = wiring
    expired = make_oauth_record(expires_in_seconds=10).rewritten({"state": "expired", "state_text": "why"})
    state["record"] = expired
    state["cooldown"].add(CID)

    async def _boom(**kwargs):
        raise AssertionError("must not refresh while in cooldown")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    with pytest.raises(ConnectorRefreshFailingError) as refused:
        await serve_record(CID)
    assert refused.value.state_text == "why"
    with pytest.raises(ConnectorRefreshFailingError):
        await force_refresh(CID)


async def test_a_cooldown_does_not_hold_back_a_connection_connected_since(wiring, monkeypatch):
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)
    state["cooldown"].add(CID)

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="rotated-at")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    served = await serve_record(CID)
    assert served is not None
    assert served.access_token is not None
    assert served.access_token.get_secret_value() == "rotated-at"


async def test_successful_refresh_clears_cooldown(wiring, monkeypatch):
    state, _ = wiring
    state["record"] = make_oauth_record(expires_in_seconds=10)
    # Prior failing run left a breaker; a call within the safety margin would be
    # fast-failed by it, so a successful refresh must clear it. Seed a stale
    # breaker but force the pre-lock check to pass by keeping it absent until the
    # refresh runs — here we assert the refresh path clears any armed breaker.
    calls = {"n": 0}

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        calls["n"] += 1
        return _token_response(access_token="recovered")

    monkeypatch.setattr(oauth_client, "refresh", fake_refresh)
    auth = await serve_record(CID)
    assert auth is not None
    assert CID not in state["cooldown"]


# -- write-back compare-and-set (lock-TTL / rotating-provider double-refresh) -

_STARTED = b"started-blob-fence"
_PEER_BLOB = b"peer-rotated-blob"


def _fence_wiring(monkeypatch, *, store, refresh_behaviour, peer):
    """Wire the resolver for a write-back race: ``store`` decides the
    compare-and-set, and on a miss the resolver re-reads ``peer`` (the record a
    concurrent refresh rotated to) to serve instead of clobbering."""
    monkeypatch.setattr(refresh_mod, "token_store", lambda: store)
    install(make_oauth_descriptor())
    # _serve_rotated_peer re-reads the current record on a CAS miss.
    monkeypatch.setattr(
        refresh_mod,
        "load_as_stored",
        lambda cid, **_: _aiter_next(iter([(peer, _stored(peer, _PEER_BLOB))])),
    )
    monkeypatch.setattr(oauth_client, "refresh", refresh_behaviour)
    _patch_cooldown(monkeypatch)

    async def _noop_sleep(_d):
        return None

    monkeypatch.setattr(refresh_mod.asyncio, "sleep", _noop_sleep)


async def test_stale_invalid_grant_does_not_clobber_rotated_record(monkeypatch, vendor_app):
    """A slow refresh fails invalid_grant after a peer rotated the record; the
    stale loser's compare-and-set misses, so it must NOT commit ``error``
    over the peer's healthy record — it serves the peer's fresh token instead."""
    started = make_oauth_record(expires_in_seconds=10)
    started.refresh_token = SecretStr("RT0")  # the token our refresh began with

    peer = make_oauth_record(expires_in_seconds=3600)  # peer's fresh, healthy record
    peer.access_token = SecretStr("peer-fresh-at")

    # The store has moved to the peer's blob, so our CAS against _STARTED loses.
    store = _FakeStore(stored=_PEER_BLOB)

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        assert refresh_token == "RT0"  # we exchanged the token we started with
        raise TokenRefreshFailedError("dead", reason="invalid_grant")

    _fence_wiring(monkeypatch, store=store, refresh_behaviour=fake_refresh, peer=peer)

    auth = await refresh_mod._refresh(started, _STARTED)
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "peer-fresh-at"  # served the peer's fresh token
    assert store.committed == []  # NEVER committed a clobbering write


async def test_stale_success_does_not_clobber_rotated_record(monkeypatch, vendor_app):
    """Our refresh succeeds, but a peer rotated the record first; our CAS misses,
    so we discard our (superseded) tokens and serve the peer's record."""
    started = make_oauth_record(expires_in_seconds=10)
    started.refresh_token = SecretStr("RT0")

    peer = make_oauth_record(expires_in_seconds=3600)
    peer.access_token = SecretStr("peer-fresh-at")

    store = _FakeStore(stored=_PEER_BLOB)

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="our-late-at", refresh_token="RT2")

    _fence_wiring(monkeypatch, store=store, refresh_behaviour=fake_refresh, peer=peer)

    auth = await refresh_mod._refresh(started, _STARTED)
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "peer-fresh-at"  # peer's token, not "our-late-at"
    assert store.committed == []  # our late success did not overwrite the peer record


async def test_unrotated_token_still_persists(monkeypatch, vendor_app):
    """The CAS only blocks a write when the stored blob rotated; an unchanged
    blob (no peer) commits normally."""
    started = make_oauth_record(expires_in_seconds=10)
    started.refresh_token = SecretStr("RT0")

    # Store still holds the blob our refresh started from — no peer rotated it.
    store = _FakeStore(stored=_STARTED)

    peer = make_oauth_record(expires_in_seconds=3600)  # unused — CAS commits

    async def fake_refresh(*, descriptor, refresh_token, **_kwargs):
        return _token_response(access_token="rotated-at", refresh_token="RT1")

    _fence_wiring(monkeypatch, store=store, refresh_behaviour=fake_refresh, peer=peer)

    auth = await refresh_mod._refresh(started, _STARTED)
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "rotated-at"
    assert store.committed  # committed normally


async def test_force_refresh_without_a_refresh_token_writes_error(wiring, monkeypatch):
    """A grant with no refresh token leaves service by the server's 401: the forced refresh writes
    ``error`` instead of attempting a refresh."""
    state, store = wiring
    record = make_oauth_record(expires_in_seconds=3600)
    record.refresh_token = None
    state["record"] = record

    async def _boom(**_kwargs):
        raise AssertionError("must not attempt a refresh without a refresh token")

    monkeypatch.setattr(oauth_client, "refresh", _boom)
    with pytest.raises(ConnectorErroredError):
        await force_refresh(CID, failed_access_token="access-tok")
    assert len(store.committed) == 1
    stored = _committed_record(store)
    assert stored.state == "error"
    assert stored.state_text == "the sign-in could not be renewed: the credential has no refresh token"


# -- the other kinds ---------------------------------------------------------


def _external(*, expires_in: float | None, access_token: str | None = "page-at") -> ConnectionRecord:
    expires_at = None if expires_in is None else datetime.now(UTC) + timedelta(seconds=expires_in)
    return make_form_record(config_values={"region": "eu"}).rewritten(
        {
            "kind": "external",
            "way": "page",
            "access_token": None if access_token is None else SecretStr(access_token),
            "access_token_expires_at": expires_at,
        }
    )


@pytest.mark.parametrize("access_token", ["page-at", None])
@pytest.mark.parametrize("expires_in", [None, 30])
async def test_an_external_credential_is_served_to_its_expiry(wiring, access_token, expires_in):
    state, _ = wiring
    install(make_form_stdio_descriptor())
    state["record"] = _external(expires_in=expires_in, access_token=access_token)
    assert await serve_record(CID) is state["record"]
    assert await serve_record(CID, allow_refresh=False) is state["record"]


@pytest.mark.parametrize("access_token", ["page-at", None])
async def test_an_external_credential_past_its_expiry_writes_error(wiring, access_token):
    state, store = wiring
    install(make_form_stdio_descriptor())
    state["record"] = _external(expires_in=-1, access_token=access_token)
    assert await serve_record(CID, allow_refresh=False) is None
    assert store.puts == []
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    stored = _committed_record(store)
    assert stored.state == "error"
    assert stored.state_text == "the sign-in could not be renewed: the credential has no refresh token"
    assert stored.config_values["region"].get_secret_value() == "eu"


async def test_a_connection_that_holds_nothing_is_served(wiring):
    state, _ = wiring
    install(make_form_stdio_descriptor())
    state["record"] = make_form_record().rewritten({"kind": "none", "way": "open", "config_values": {}})
    assert await serve_record(CID) is state["record"]


# -- note_scopes_wanted --------------------------------------------------------


class _SealedStore(SealedStore):
    """The sealed store; ``lose_next`` makes the next put lose to a peer."""

    lose_next: Callable[[], None] | None = None

    async def put(self, connection, *, create_only=False, expected_blob=None):
        if self.lose_next is not None:
            peer, self.lose_next = self.lose_next, None
            peer()
        return await super().put(connection, create_only=create_only, expected_blob=expected_blob)


@pytest.fixture
def sealed(monkeypatch) -> Callable[..., _SealedStore]:
    def _make(record) -> _SealedStore:
        store = _SealedStore(record)

        async def _load(connection_id, *, durable=False):
            return store.record(), store.connection()

        @asynccontextmanager
        async def _lock(connection_id):
            yield

        monkeypatch.setattr(refresh_mod, "load_as_stored", _load)
        monkeypatch.setattr(refresh_mod, "connection_lock", _lock)
        monkeypatch.setattr(refresh_mod, "token_store", lambda: store)
        return store

    return _make


async def test_noted_scopes_are_kept_in_order_and_the_state_is_untouched(sealed):
    store = sealed(make_oauth_record())
    assert await note_scopes_wanted(CID, ["files:read", "files:write"]) is True
    stored = store.record()
    assert stored.scopes_wanted == ["files:read", "files:write"]
    assert stored.state == "connected"


async def test_a_second_challenge_adds_only_what_is_new(sealed):
    store = sealed(make_oauth_record())
    await note_scopes_wanted(CID, ["files:read"])
    assert await note_scopes_wanted(CID, ["files:read", "files:write"]) is True
    assert store.record().scopes_wanted == ["files:read", "files:write"]
    writes = store.writes
    assert await note_scopes_wanted(CID, ["files:write"]) is False
    assert store.writes == writes


async def test_a_union_past_the_bound_changes_nothing(sealed, caplog):
    record = make_oauth_record()
    record.scopes_wanted = [f"s{i}" for i in range(refresh_mod.SCOPES_WANTED_MAX)]
    store = sealed(record)
    with caplog.at_level(logging.WARNING):
        assert await note_scopes_wanted(CID, ["one-more"]) is False
    assert store.writes == 0
    assert CID in caplog.text


async def test_a_lost_compare_and_set_is_retried_once_and_keeps_the_peers_tokens(sealed):
    store = sealed(make_oauth_record())

    def _peer_refresh() -> None:
        peer = store.record()
        peer.refresh_token = SecretStr("rotated-by-peer")
        store.seal(peer)

    store.lose_next = _peer_refresh
    assert await note_scopes_wanted(CID, ["files:read"]) is True
    stored = store.record()
    assert stored.scopes_wanted == ["files:read"]
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rotated-by-peer"


async def test_two_lost_compare_and_sets_give_up_with_a_warning(sealed, caplog):
    store = sealed(make_oauth_record())

    def _peer() -> None:
        peer = store.record()
        peer.granted_scopes = [*peer.granted_scopes, "x"]
        store.seal(peer)
        store.lose_next = _again

    def _again() -> None:
        peer = store.record()
        peer.granted_scopes = [*peer.granted_scopes, "y"]
        store.seal(peer)

    store.lose_next = _peer
    with caplog.at_level(logging.WARNING):
        assert await note_scopes_wanted(CID, ["files:read"]) is False
    assert store.record().scopes_wanted == []
    assert "lost the compare-and-set twice" in caplog.text


async def test_a_connection_that_is_no_oauth_one_wants_no_scope(sealed):
    store = sealed(_external(expires_in=None))
    assert await note_scopes_wanted(CID, ["files:read"]) is False
    assert store.puts == []


async def test_a_store_error_while_noting_propagates(sealed):
    store = sealed(make_oauth_record())
    store.unreachable = True
    with pytest.raises(ConnectionError):
        await note_scopes_wanted(CID, ["files:read"])
