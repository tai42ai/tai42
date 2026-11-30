"""The refresh of a grant: where it is refreshed, the issuer table, optional refresh token and expiry, and the
section that finishes whatever cancels its caller.

The token endpoint is a loopback protocol fixture; the store is an in-memory compare-and-set fake.
"""

from __future__ import annotations

import asyncio
import time
import types
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor, OAuthEndpoints, OAuthSignIn
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.connectors.oauth import crypto, discovery
from tai42_skeleton.connectors.runtime import refresh_owner
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorErroredError,
    ConnectorRefreshFailingError,
    serve_record,
)
from tai42_skeleton.connectors.store import client_store

from .client_store_fake import FakeClientStore
from .conftest import CID, install, make_discovered_descriptor, oauth_way
from .credential_path import job_loop
from .oauth_fakes import FakeOAuthServer, Reply, serve

APP = "app-1"
SECRET = "remote-app-secret"


class _Store:
    """The durable compare-and-set over the sealed blob, modelling the database and the cache writes."""

    def __init__(self, record: ConnectionRecord, *, write_delay: float = 0.0) -> None:
        self.blob = self.seal(record)
        self.write_delay = write_delay
        self.database: list[bytes] = []
        self.cache: list[bytes] = []
        self.puts: list[tuple[bytes, bytes | None]] = []

    @staticmethod
    def seal(record: ConnectionRecord) -> bytes:
        return crypto.encrypt(record.to_storage_json().encode(), aad=record.connection_id)

    def record(self) -> ConnectionRecord:
        return ConnectionRecord.model_validate_json(crypto.decrypt(self.blob, aad=CID))

    async def put(self, connection_id, blob, *, create_only=False, expected_blob=None, session_expires_at=None):
        self.puts.append((blob, expected_blob))
        if expected_blob is not None and expected_blob != self.blob:
            return False
        if self.write_delay:
            await asyncio.sleep(self.write_delay)
        self.database.append(blob)
        self.blob = blob
        if self.write_delay:
            await asyncio.sleep(self.write_delay)
        self.cache.append(blob)
        return True


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TAI_URL_GUARD_ALLOW_CIDRS", '["127.0.0.0/8"]')
    reset_all_settings()
    discovery.reset_discovery_cache()
    refresh_owner.reset()
    yield
    discovery.reset_discovery_cache()
    refresh_owner.reset()


@pytest.fixture
def fake() -> Iterator[FakeOAuthServer]:
    yield from serve()


class _Wiring:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.store: _Store | None = None
        self.cooldown: set[str] = set()
        self.lock_gate: asyncio.Event | None = None

    def use(self, record: ConnectionRecord, descriptor: ConnectorDescriptor, **store_kwargs) -> _Store:
        self.store = _Store(record, **store_kwargs)
        install(descriptor)
        return self.store


@pytest.fixture
def wiring(monkeypatch: pytest.MonkeyPatch, client_store_fake: FakeClientStore) -> _Wiring:
    w = _Wiring(monkeypatch)

    async def _load(connection_id):
        assert w.store is not None
        return w.store.record(), w.store.blob

    @asynccontextmanager
    async def _lock(connection_id):
        if w.lock_gate is not None:
            await w.lock_gate.wait()
        yield

    async def _active(cid):
        return cid in w.cooldown

    async def _open(cid):
        w.cooldown.add(cid)

    async def _clear(cid):
        w.cooldown.discard(cid)

    async def _claim(cid, seconds):
        return True

    monkeypatch.setattr(refresh_mod, "load_record_with_blob", _load)
    monkeypatch.setattr(refresh_mod, "connection_lock", _lock)
    monkeypatch.setattr(refresh_mod, "token_store", lambda: w.store)
    monkeypatch.setattr(refresh_mod, "refresh_cooldown_active", _active)
    monkeypatch.setattr(refresh_mod, "open_refresh_cooldown", _open)
    monkeypatch.setattr(refresh_mod, "clear_refresh_cooldown", _clear)
    monkeypatch.setattr(refresh_mod, "claim_keep_alive", _claim)
    monkeypatch.setattr(refresh_mod, "TRANSIENT_BACKOFF_BASE_SECONDS", 0.0)
    refresh_mod.reset_keep_alive_stamps()
    return w


def _record(
    *,
    grant: ConnectionGrant | None,
    refresh_token: str | None = "rt-old",
    expires_in: float | None = -10,
    provider_id: str = "remote",
) -> ConnectionRecord:
    now = datetime.now(UTC)
    return ConnectionRecord(
        connection_id=CID,
        connector_id=provider_id,
        kind="oauth",
        way="signin",
        owner=DEPLOYMENT_PRINCIPAL,
        account_identity="a@example.com",
        enabled_sub_services=["files"],
        granted_scopes=["files.read"],
        access_token=SecretStr("at-old"),
        refresh_token=SecretStr(refresh_token) if refresh_token else None,
        access_token_expires_at=None if expires_in is None else now + timedelta(seconds=expires_in),
        state="connected",
        grant=grant,
        created_at=now,
    )


def _vendor_app(issuer: str, secret: str = SECRET) -> None:
    """Set the ``remote`` connector's vendor app ``APP`` at ``issuer`` in the active (fake) client store."""
    store = client_store.active_client_store()
    assert isinstance(store, FakeClientStore)
    store.rows = [row for row in store.rows if row.source != "manual"]
    store.add_row(
        connector_id="remote",
        issuer=issuer,
        client_id=APP,
        source="manual",
        client_secret=secret,
        auth_method="client_secret_post",
    )


def _publish(fake: FakeOAuthServer, servers: tuple[str, ...] = ("/a",)) -> str:
    """The MCP server listing ``servers``, the vendor app at ``/a``; returns the MCP URL."""
    _vendor_app(f"{fake.base}/a")
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    fake.json("/prm", {"resource": mcp, "authorization_servers": [f"{fake.base}{p}" for p in servers]})
    for path in servers:
        fake.authorization_server(path)
    return mcp


def _rotating(fake: FakeOAuthServer, path: str = "/a/token", *, delay: float = 0.0) -> None:
    fake.route(
        "POST",
        path,
        Reply(body={"access_token": "at-new", "refresh_token": "rt-rotated", "expires_in": 3600}, delay=delay),
    )


def _assert_errored(record: ConnectionRecord, cause: str) -> None:
    """The record is ``error``, its error text the refusal's cause."""
    assert record.state == "error"
    assert record.state_error is not None
    assert cause in record.state_error


def _token_requests(fake: FakeOAuthServer) -> list:
    return [r for r in fake.received if r.path.endswith("/token")]


# -- where a grant is refreshed --------------------------------------------------------


async def test_a_grant_is_refreshed_at_its_server_with_its_resource(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = _publish(fake)
    grant = ConnectionGrant(issuer=f"{fake.base}/a", resource="https://published.example.com/mcp", client_id=APP)
    store = wiring.use(_record(grant=grant), make_discovered_descriptor(mcp_url=mcp))
    _rotating(fake)
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "at-new"
    (request,) = _token_requests(fake)
    assert request.form["resource"] == "https://published.example.com/mcp"
    assert request.form["client_id"] == APP
    assert request.form["refresh_token"] == "rt-old"
    stored = store.record()
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rt-rotated"
    assert stored.state == "connected"


async def test_expired_with_no_refresh_token_writes_error(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = _publish(fake)
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP), refresh_token=None),
        make_discovered_descriptor(mcp_url=mcp),
    )
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "the grant has no refresh token")
    assert _token_requests(fake) == []


async def test_a_short_lived_token_with_no_refresh_token_is_served_its_whole_life(
    wiring: _Wiring, fake: FakeOAuthServer
):
    mcp = _publish(fake)
    wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP), refresh_token=None, expires_in=30),
        make_discovered_descriptor(mcp_url=mcp),
    )
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "at-old"
    assert fake.received == []


async def test_a_token_with_no_expiry_is_served_without_a_refresh(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = _publish(fake)
    wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP), refresh_token=None, expires_in=None),
        make_discovered_descriptor(mcp_url=mcp),
    )
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "at-old"
    assert fake.received == []


# -- the issuer table -------------------------------------------------------------------


async def test_a_server_that_adds_a_second_server_first_moves_no_grant(
    wiring: _Wiring, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    mcp = _publish(fake, servers=("/b", "/a"))
    client_store_fake.add_row(connector_id="remote", issuer=f"{fake.base}/a", client_id="stored-1", source="manual")
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id="stored-1")),
        make_discovered_descriptor(mcp_url=mcp),
    )
    _rotating(fake)
    await serve_record(CID)
    assert [r.path for r in _token_requests(fake)] == ["/a/token"]
    assert store.record().state == "connected"


async def test_the_grants_server_no_longer_listed_writes_error(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = _publish(fake, servers=("/b",))
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP)), make_discovered_descriptor(mcp_url=mcp)
    )
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "no longer lists the grant's issuer")
    assert _token_requests(fake) == []


async def test_a_record_with_no_grant_has_no_client_and_writes_error(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = _publish(fake)
    store = wiring.use(_record(grant=None), make_discovered_descriptor(mcp_url=mcp))
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "the record holds no grant to resolve a stored client from")
    assert _token_requests(fake) == []


def _declared_at(fake: FakeOAuthServer) -> ConnectorDescriptor:
    """The ``remote`` connector with its sign-in declared at ``/d`` in place of discovered."""
    discovered = make_discovered_descriptor()
    subs = {sid: sub.model_copy(update={"scopes": ["files.read"]}) for sid, sub in discovered.sub_services.items()}
    sign_in = OAuthSignIn(
        endpoints=OAuthEndpoints(authorize=f"{fake.base}/d/authorize", token=f"{fake.base}/d/token"),
        issuer=f"{fake.base}/d",
    )
    return discovered.model_copy(update={"ways": [oauth_way(sign_in)], "sub_services": subs})


async def test_a_grant_of_the_declared_issuer_refreshes_the_declared_way_with_the_vendor_app(
    wiring: _Wiring, fake: FakeOAuthServer
):
    from tai42_kit.loop_bound import release_loop_bound_resources

    _vendor_app(f"{fake.base}/d")
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/d", resource="https://r.example.com", client_id=APP)),
        _declared_at(fake),
    )
    _rotating(fake, "/d/token")
    try:
        await serve_record(CID)
    finally:
        await release_loop_bound_resources()
    (request,) = _token_requests(fake)
    assert request.path == "/d/token"
    assert "resource" not in request.form
    assert request.form["client_id"] == APP
    assert store.record().state == "connected"


async def test_a_stored_client_grant_under_a_descriptor_declared_again_writes_error(
    wiring: _Wiring, fake: FakeOAuthServer
):
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id="stored-1")), _declared_at(fake)
    )
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "declares the issuer")
    assert fake.received == []


async def test_a_refused_dynamic_client_is_marked_dead_and_writes_error(
    wiring: _Wiring, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    mcp = _publish(fake)
    issuer = f"{fake.base}/a"
    row = client_store_fake.add_row(
        connector_id="remote", issuer=issuer, client_id="dyn-1", source="dynamic", redirect_uri="https://x/cb"
    )
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=issuer, client_id="dyn-1")),
        make_discovered_descriptor(mcp_url=mcp),
    )
    await discovery.discover(mcp)
    fake.clear()
    fake.route("POST", "/a/token", Reply(status=401, body={"error": "invalid_client"}))
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "refresh failed with invalid_client")
    assert client_store_fake.row(row.client_row_id).dead
    # The cached documents were dropped: the next resolution discovers afresh.
    await discovery.discover(mcp)
    assert [r.path for r in fake.received if r.path == "/prm"] == ["/prm"]


async def test_a_dead_dynamic_client_takes_the_terminal_transition_before_sending(
    wiring: _Wiring, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    mcp = _publish(fake)
    issuer = f"{fake.base}/a"
    client_store_fake.add_row(connector_id="remote", issuer=issuer, client_id="dyn-1", source="dynamic", dead=True)
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=issuer, client_id="dyn-1")), make_discovered_descriptor(mcp_url=mcp)
    )
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "refused the client 'dyn-1'")
    assert _token_requests(fake) == []


async def test_a_removed_client_row_takes_the_terminal_transition_before_sending(
    wiring: _Wiring, fake: FakeOAuthServer
):
    mcp = _publish(fake)
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id="gone-1")),
        make_discovered_descriptor(mcp_url=mcp),
    )
    with pytest.raises(ConnectorErroredError):
        await serve_record(CID)
    _assert_errored(store.record(), "is no longer stored")
    assert _token_requests(fake) == []


async def test_a_refused_manual_client_is_a_failing_refresh_until_its_credentials_are_set_again(
    wiring: _Wiring, fake: FakeOAuthServer, client_store_fake: FakeClientStore, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(refresh_mod, "TRANSIENT_RETRY_BUDGET", 1)
    mcp = _publish(fake)
    issuer = f"{fake.base}/a"
    await client_store_fake.put_manual("remote", issuer, "app-1", "wrong-secret", "client_secret_post")
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=issuer, client_id="app-1")), make_discovered_descriptor(mcp_url=mcp)
    )
    fake.route("POST", "/a/token", Reply(status=401, body={"error": "invalid_client"}))
    with pytest.raises(ConnectorRefreshFailingError):
        await serve_record(CID)
    assert store.record().state == "expired"
    (manual,) = client_store_fake.rows
    assert not manual.dead

    await client_store_fake.put_manual("remote", issuer, "app-1", "right-secret", "client_secret_post")
    wiring.cooldown.clear()
    fake.clear()
    fake.route("POST", "/a/token", Reply(body={"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 60}))
    auth = await serve_record(CID)
    assert auth is not None
    assert auth.access_token is not None
    assert auth.access_token.get_secret_value() == "at-new"
    assert store.record().state == "connected"
    (sent,) = _token_requests(fake)
    assert sent.form["client_secret"] == "right-secret"


async def test_a_vendor_app_secret_changed_between_two_attempts_is_used_by_the_second(
    wiring: _Wiring, fake: FakeOAuthServer, monkeypatch: pytest.MonkeyPatch
):
    mcp = _publish(fake)
    wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP)),
        make_discovered_descriptor(mcp_url=mcp),
    )
    fake.route(
        "POST",
        "/a/token",
        [Reply(status=503), Reply(body={"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 60})],
    )
    real_sleep = asyncio.sleep

    async def _rotate_then_sleep(seconds):
        _vendor_app(f"{fake.base}/a", "rotated-secret")
        await real_sleep(0)

    monkeypatch.setattr(refresh_mod.asyncio, "sleep", _rotate_then_sleep)
    await serve_record(CID)
    first, second = _token_requests(fake)
    assert first.form["client_secret"] == SECRET
    assert second.form["client_secret"] == "rotated-secret"


async def test_a_discovery_failure_spends_the_transient_budget(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=None)  # no protected-resource document anywhere
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP)), make_discovered_descriptor(mcp_url=mcp)
    )
    with pytest.raises(ConnectorRefreshFailingError):
        await serve_record(CID)
    assert store.record().state == "expired"
    assert len(fake.requests_to("/mcp", "POST")) == refresh_mod.TRANSIENT_RETRY_BUDGET


# -- the section finishes ----------------------------------------------------------------


def _slow_rotation(wiring: _Wiring, fake: FakeOAuthServer, *, delay: float = 0.6) -> _Store:
    mcp = _publish(fake)
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP)),
        make_discovered_descriptor(mcp_url=mcp),
    )
    _rotating(fake, delay=delay)
    return store


def _assert_rotated(store: _Store) -> None:
    stored = store.record()
    assert stored.refresh_token is not None
    assert stored.refresh_token.get_secret_value() == "rt-rotated"
    assert stored.state == "connected"


async def _warm(fake: FakeOAuthServer) -> None:
    # Fetch the documents first, so the timing below measures only the refresh section.
    await discovery.discover(f"{fake.base}/mcp", bound_issuer=f"{fake.base}/a")


async def test_a_caller_cut_by_wait_for_waits_for_the_write_back(wiring: _Wiring, fake: FakeOAuthServer):
    store = _slow_rotation(wiring, fake)
    await _warm(fake)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(serve_record(CID), 0.2)
    assert time.monotonic() - started >= 0.55
    _assert_rotated(store)


async def test_the_same_from_a_job_loop(wiring: _Wiring, fake: FakeOAuthServer):
    store = _slow_rotation(wiring, fake)
    await _warm(fake)

    async def _caller():
        return await asyncio.wait_for(serve_record(CID), 0.2)

    with job_loop() as job, pytest.raises(TimeoutError):
        await job.run_awaited(_caller())
    _assert_rotated(store)


@types.coroutine
def _counting(coro, counter: list[int]):
    """Await ``coro``, counting every suspension (each one is a later wake-up of the caller)."""
    it = coro.__await__()
    value = None
    error: BaseException | None = None
    while True:
        try:
            yielded = it.send(value) if error is None else it.throw(error)
        except StopIteration as stop:
            return stop.value
        counter[0] += 1
        try:
            value = yield yielded
            error = None
        except BaseException as exc:  # a cancellation delivered to the caller
            value = None
            error = exc


async def test_a_caller_cut_by_an_anyio_scope_waits_without_spinning(wiring: _Wiring, fake: FakeOAuthServer):
    store = _slow_rotation(wiring, fake)
    await _warm(fake)
    suspensions = [0]
    started = time.monotonic()
    with anyio.move_on_after(0.2) as scope:
        await _counting(serve_record(CID), suspensions)
    assert scope.cancelled_caught
    assert time.monotonic() - started >= 0.55
    _assert_rotated(store)
    assert suspensions[0] < 20


async def test_a_caller_cut_while_waiting_for_the_lock_stops_at_once_and_sends_nothing(
    wiring: _Wiring, fake: FakeOAuthServer
):
    _slow_rotation(wiring, fake)
    wiring.lock_gate = asyncio.Event()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(serve_record(CID), 0.2)
    assert time.monotonic() - started < 0.5
    assert _token_requests(fake) == []


async def test_a_slow_write_back_completes_before_the_section_ends(wiring: _Wiring, fake: FakeOAuthServer):
    mcp = _publish(fake)
    store = wiring.use(
        _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP)),
        make_discovered_descriptor(mcp_url=mcp),
        write_delay=0.3,
    )
    _rotating(fake)
    await _warm(fake)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(serve_record(CID), 0.1)
    assert len(store.database) == 1
    assert len(store.cache) == 1
    _assert_rotated(store)
