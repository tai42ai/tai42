"""A managed OAuth connection end to end, for the listing and reload tests of the credential path.

One installed connector ``acme`` with a declared sign-in, whose ``mail`` server is a real loopback MCP
server (:mod:`mcp_fakes`) and whose token endpoint is a loopback protocol fixture (:mod:`oauth_fakes`);
the connection's record — the deployment's own, resolved only where its owner is bound as the acting
principal (:func:`as_the_owner`) — lives sealed in an in-memory compare-and-set store wired under the
real resolver, its vendor app in the client store fake.
Every store read, lock take, store write and token request is counted, so a test asserts what a
listing touched. A real second event loop in its own thread stands for the serving loop when a test
binds it as the refresh owner.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import threading
from collections.abc import Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionFacts, ConnectionGrant, ConnectionRecord, ConnectionState
from tai42_contract.connectors.providers import (
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    OAuthEndpoints,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until, poll_until_blocking

import tai42_skeleton.connectors.managed_listing as listing_mod
import tai42_skeleton.connectors.runtime.refresh as refresh_mod
import tai42_skeleton.connectors.runtime.resolver as resolver_mod
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.connectors.managed_listing import mounted_server
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import refresh_owner
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, open_record, sealed_connection

from .client_store_fake import FakeClientStore
from .mcp_fakes import FakeMcpServer
from .oauth_fakes import FakeOAuthServer, Reply

CONNECTION_ID = "33333333-3333-4333-8333-333333333333"
VENDOR_APP_CLIENT_ID = "client-123"


class SealedStore:
    """One connection's record, sealed as the real store holds it, behind a compare-and-set ``put``.

    ``puts`` holds every write tried with its ``expected_blob``; ``writes`` counts the committed ones.
    """

    def __init__(self, record: ConnectionRecord | None = None) -> None:
        self.facts: ConnectionFacts | None = None
        self.blob: bytes | None = None
        self.session_expires_at: datetime | None = None
        self.puts: list[tuple[StoredConnection, bytes | None]] = []
        self.writes = 0
        self.usable_reads = 0
        self.unreachable = False
        if record is not None:
            self.seal(record)

    def seal(self, record: ConnectionRecord) -> None:
        self._keep(sealed_connection(record))

    def _keep(self, connection: StoredConnection) -> None:
        self.facts, self.blob = connection.facts, connection.blob
        self.session_expires_at = connection.session_expires_at

    def connection(self) -> StoredConnection:
        if self.facts is None or self.blob is None:
            raise AssertionError("no record stored")
        return StoredConnection(facts=self.facts, blob=self.blob, session_expires_at=self.session_expires_at)

    def record(self) -> ConnectionRecord:
        return open_record(self.connection())

    async def put(
        self, connection: StoredConnection, *, create_only: bool = False, expected_blob: bytes | None = None
    ) -> bool:
        self.puts.append((connection, expected_blob))
        if self.unreachable:
            raise ConnectionError("store unreachable")
        if expected_blob is not None and expected_blob != self.blob:
            return False
        self._keep(connection)
        self.writes += 1
        return True

    async def usable_connections(self, connector_id: str, principal: str) -> list[StoredConnection]:
        self.usable_reads += 1
        if self.unreachable:
            raise ConnectionError("store unreachable")
        if self.blob is None or connector_id != "acme":
            return []
        connection = self.connection()
        if connection.facts.visibility != "shared" and connection.facts.owner != principal:
            return []
        return [connection]


class CredentialPath:
    """The wiring and its counters; see the module docstring."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mcp_server: FakeMcpServer,
        oauth: FakeOAuthServer,
        client_store: FakeClientStore,
    ) -> None:
        monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(32))).decode())
        monkeypatch.setenv("CONNECTORS_STATE_HMAC_KEY", base64.b64encode(bytes(range(32, 64))).decode())
        reset_all_settings()
        self.mcp = mcp_server
        self.oauth = oauth
        self.store = SealedStore()
        self.loads = 0
        self.locks = 0
        self.lock_held = False
        self.cooldown = False
        # Other connections, read-only: a sealed record to serve, or an exception its load raises.
        self.others: dict[str, ConnectionRecord | BaseException] = {}
        self.descriptor = ConnectorDescriptor(
            id="acme",
            category="productivity",
            ways=[
                ConnectorWay(
                    id="signin",
                    label="Sign in",
                    credential=WayCredential(
                        kind="oauth",
                        oauth=OAuthSignIn(
                            endpoints=OAuthEndpoints(authorize=f"{oauth.base}/authorize", token=f"{oauth.base}/token"),
                            issuer=oauth.base,
                        ),
                    ),
                )
            ],
            sub_services={
                "mail": SubServiceDescriptor(
                    id="mail",
                    display_name="Mail",
                    scopes=["mail.read"],
                    mcp_server=McpServerDescriptor(type="http", url=mcp_server.url),
                ),
            },
        )
        registry.reset_registry()
        registry.register_connector(
            InstalledConnector(item="acme", plugin="acme", display_name="Acme", connector=self.descriptor)
        )
        self.entry = mounted_server(registry.get_connector("acme"), "mail", None, None).config
        client_store.add_row(
            connector_id="acme",
            issuer=oauth.base,
            client_id=VENDOR_APP_CLIENT_ID,
            source="manual",
            client_secret="secret-xyz",
        )

        async def _load(connection_id: str, *, durable: bool = False) -> tuple[ConnectionRecord, StoredConnection]:
            self.loads += 1
            if connection_id != CONNECTION_ID:
                other = self.others[connection_id]
                if isinstance(other, BaseException):
                    raise other
                return other, sealed_connection(other)
            if self.store.unreachable:
                raise ConnectionError("store unreachable")
            if self.store.blob is None:
                raise ConnectionNotFoundError(connection_id)
            return self.store.record(), self.store.connection()

        async def _load_sealed(connection_id: str, *, durable: bool = False) -> StoredConnection:
            await _load(connection_id, durable=durable)
            return self.store.connection()

        @asynccontextmanager
        async def _lock(connection_id: str):
            self.locks += 1
            await poll_until(lambda: not self.lock_held)
            yield

        async def _cooldown_active(connection_id: str) -> bool:
            return self.cooldown

        async def _none(connection_id: str) -> None:
            return None

        monkeypatch.setattr(refresh_mod, "load_as_stored", _load)
        monkeypatch.setattr(refresh_mod, "connection_lock", _lock)
        monkeypatch.setattr(refresh_mod, "token_store", lambda: self.store)
        monkeypatch.setattr(refresh_mod, "refresh_cooldown_active", _cooldown_active)
        monkeypatch.setattr(refresh_mod, "open_refresh_cooldown", _none)
        monkeypatch.setattr(refresh_mod, "clear_refresh_cooldown", _none)
        monkeypatch.setattr(resolver_mod, "token_store", lambda: self.store)
        monkeypatch.setattr(resolver_mod, "load_as_stored", _load)
        monkeypatch.setattr(listing_mod, "load_connection", _load_sealed)
        refresh_owner.reset()
        mcp_server.reset()
        oauth.clear()

    # -- the record ------------------------------------------------------------------------------

    def connect(
        self,
        *,
        expires_in: float = 3600,
        access_token: str = "at-old",
        refresh_token: str | None = "rt-old",
        state: ConnectionState = "connected",
    ) -> None:
        now = datetime.now(UTC)
        held = state != "revoked"
        self.store.seal(
            ConnectionRecord(
                owner=DEPLOYMENT_PRINCIPAL,
                connection_id=CONNECTION_ID,
                connector_id="acme",
                connector_display_name="Acme",
                way="signin",
                kind="oauth",
                account_identity="alice@example.invalid",
                enabled_sub_services=["mail"],
                granted_scopes=["mail.read"],
                access_token=SecretStr(access_token) if held else None,
                refresh_token=SecretStr(refresh_token) if held and refresh_token is not None else None,
                access_token_expires_at=now + timedelta(seconds=expires_in),
                state=state,
                grant=ConnectionGrant(issuer=self.oauth.base, client_id=VENDOR_APP_CLIENT_ID),
                created_at=now,
                credential_written_at=now,
                single=True,
            )
        )

    def stored(self) -> ConnectionRecord:
        return self.store.record()

    # -- the token endpoint ------------------------------------------------------------------------

    def token_endpoint(
        self,
        *,
        delay: float = 0.0,
        status: int = 200,
        body: dict | None = None,
        hold: Callable[[], object] | None = None,
    ) -> None:
        """Answer every refresh with a rotated pair (after ``delay`` seconds, and once ``hold`` returns)."""
        self.oauth.route(
            "POST",
            "/token",
            Reply(
                status=status,
                delay=delay,
                hold=hold,
                body=body
                if body is not None
                else {"access_token": "at-new", "refresh_token": "rt-rotated", "expires_in": 3600},
            ),
        )

    @property
    def token_requests(self) -> int:
        return len(self.oauth.requests_to("/token", "POST"))

    # -- what reached the MCP server ---------------------------------------------------------------

    @property
    def attempts(self) -> list[str | None]:
        """The ``Authorization`` of every connection attempt (``initialize``) the server received."""
        return [seen.authorization for seen in self.mcp.initializes]


@contextmanager
def owner_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """A long-lived loop in its own thread, bound as the refresh owner (the serving loop's stand-in).

    It closes as ``asyncio.run`` closes its loop: once the refresh owner is shut down and the kit's
    resources kept for the loop are released, every task still on the loop (a late start's apply
    the test did not wait out, say) is cancelled and run to its end, so whatever it holds is
    released before the loop closes. A
    task that fails instead of ending on its cancellation fails the teardown.
    """

    async def _bind() -> None:
        refresh_owner.bind_to_running_loop()

    async def _close() -> None:
        await refresh_owner.aclose()
        await _end_loop_resources()

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        asyncio.run_coroutine_threadsafe(_bind(), loop).result(WAIT_TIMEOUT_S)
        yield loop
    finally:
        try:
            asyncio.run_coroutine_threadsafe(_close(), loop).result(WAIT_TIMEOUT_S)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            poll_until_blocking(lambda: not thread.is_alive())
            loop.close()


class JobLoop:
    """An in-process backend job's own loop, run the way the backends run it: one job at a time.

    Each :meth:`run` is one job: on a thread of its own, in a copy of the caller's context, the
    loop runs exactly the coroutine it is handed (``run_until_complete``) and then stops. A task
    the job left on the loop runs again only when a later job runs on the same loop, as on a pool
    that reuses its job loops; a test that runs one job models a pool that makes a loop per job
    and never runs it again.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def run(self, coro: Any, timeout: float = WAIT_TIMEOUT_S) -> Any:
        """Run ``coro`` as one job on this loop from this (non-loop) thread, and return its result."""
        outcome: list[Any] = []
        failure: list[BaseException] = []

        def _job() -> None:
            try:
                outcome.append(self.loop.run_until_complete(coro))
            except BaseException as error:
                failure.append(error)

        thread = threading.Thread(target=contextvars.copy_context().run, args=(_job,), daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError(f"the job did not end within {timeout}s")
        if failure:
            raise failure[0]
        return outcome[0]

    async def run_awaited(self, coro: Any, timeout: float = WAIT_TIMEOUT_S) -> Any:
        """Run ``coro`` as one job on this loop from a running loop, which it does not block."""
        return await asyncio.to_thread(self.run, coro, timeout)


@contextmanager
def job_loop() -> Iterator[JobLoop]:
    """An in-process backend job's own loop (:class:`JobLoop`), apart from the serving loop.

    At exit the kit's resources kept for the loop are released and its left tasks are ended, on
    one last run of the loop, as at :func:`owner_loop`'s close, and the loop is closed.
    """
    loop = asyncio.new_event_loop()
    job = JobLoop(loop)
    try:
        yield job
    finally:
        try:
            job.run(_end_loop_resources())
        finally:
            loop.close()


async def _end_loop_resources() -> None:
    """On the running loop, at its close: release the kit's resources kept for the loop, end the left
    tasks, then the async generators and the executor."""
    from tai42_kit.loop_bound import release_loop_bound_resources

    await release_loop_bound_resources()
    await _end_left_tasks()
    loop = asyncio.get_running_loop()
    await loop.shutdown_asyncgens()
    await loop.shutdown_default_executor()


async def _end_left_tasks() -> None:
    """Cancel every other task on the running loop and wait for each to end; one that failed instead raises."""
    left = asyncio.all_tasks() - {asyncio.current_task()}
    for task in left:
        task.cancel()
    await asyncio.gather(*left, return_exceptions=True)
    failures = [error for task in left if not task.cancelled() and (error := task.exception()) is not None]
    if failures:
        raise BaseExceptionGroup("tasks left on the loop failed when cancelled", failures)


async def as_the_owner[T](coro: Coroutine[Any, Any, T]) -> T:
    """Await ``coro`` with the connection's owner bound as the acting principal, as a request of theirs binds it."""
    owner = CallerIdentity(user_id=DEPLOYMENT_PRINCIPAL, principal=DEPLOYMENT_PRINCIPAL, key_fingerprint="")
    with execution_identity_scope(owner):
        return await coro


def on_loop(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    """Run ``coro`` on ``loop`` from this (non-loop) thread and return its result."""
    return asyncio.run_coroutine_threadsafe(coro, loop).result(WAIT_TIMEOUT_S)


def bind_as_serving(state: LifecycleState, loop: asyncio.AbstractEventLoop) -> None:
    """Bind ``loop`` (running in its own thread) as ``state``'s serving loop, from inside that loop."""

    async def _bind() -> None:
        state.bind_serving_loop()

    on_loop(loop, _bind())
