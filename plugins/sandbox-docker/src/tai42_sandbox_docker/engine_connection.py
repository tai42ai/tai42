"""The provider's connection to its Docker engine: the REST client, the attach of an exec, and their errors, typed.

Both clients dial the one endpoint the settings name, under the one mTLS client identity. Every
engine error and connection failure leaves here as a :class:`SandboxError`, and one that shows the
daemon gone is told to the listener the connection was made with.
"""

from __future__ import annotations

import contextlib
import ssl
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp  # pyright: ignore[reportMissingImports]
from aiodocker import Docker  # pyright: ignore[reportMissingImports]
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError
from tai42_kit.loop_bound import LoopRegistryMap, ResourceRegistry
from tai42_kit.loop_bound.registry import CleanupFn

from tai42_sandbox_docker.attach import ExecAttacher, ExecAttachment
from tai42_sandbox_docker.engine_endpoint import EngineEndpoint, TcpEndpoint, resolve_engine_endpoint, rest_connector
from tai42_sandbox_docker.settings import DockerSandboxSettings

# aiodocker re-types an aiohttp connection failure raised mid-request as a ``DockerError`` of this
# status: the daemon went away.
ENGINE_UNREACHABLE_STATUS = 900


class EngineClients(ResourceRegistry):
    """One event loop's REST client of one engine connection, closed with the loop's kit resources."""

    async def client(self, create: Callable[[], Docker]) -> Docker:
        """The loop's client, made by ``create`` on its first use."""

        async def _make() -> tuple[Docker, CleanupFn]:
            client = create()

            async def _close() -> None:
                await client.close()
                await client.connector.close()

            return client, _close

        return await self._get_or_init_resource("client", _make)


class EngineConnection:
    """The connection to the engine the settings name, made only when first used."""

    def __init__(
        self,
        settings: Callable[[], DockerSandboxSettings],
        *,
        docker: Any | None = None,
        attach: ExecAttacher | None = None,
        on_engine_gone: Callable[[], None] = lambda: None,
    ) -> None:
        """Connect as ``settings`` reads; ``docker`` and ``attach`` stand in for the REST client and the exec attach.

        ``on_engine_gone`` is called, on the loop of the call, each time a call finds the daemon gone.
        """
        self._settings = settings
        self._injected_attach = attach
        self._injected_client = docker
        self._on_engine_gone = on_engine_gone
        # A client is bound to the event loop it first ran on; exec handles riding it outlive a retire.
        self._clients = LoopRegistryMap(EngineClients, across_epochs=True)
        self._endpoint: tuple[EngineEndpoint, ssl.SSLContext | None] | None = None

    async def client(self) -> Any:
        """The REST client of the engine for the running event loop, one per loop until the loop's release.

        The release of the loop's kit resources closes it with the connector it dials through.
        """
        if self._injected_client is not None:
            return self._injected_client
        try:
            return await self._clients.current().client(self._create_client)
        except (OSError, aiohttp.ClientError, DockerError) as exc:
            raise self.connect_error(exc) from exc

    def _create_client(self) -> Docker:
        """The aiodocker client of the configured engine, its endpoint and TLS taken from the settings only.

        Every endpoint kind is dialed through the connector the endpoint builds
        (:func:`rest_connector`), so aiodocker never picks a socket from a docker context nor
        builds a TLS context from ``DOCKER_TLS_VERIFY`` / ``DOCKER_CERT_PATH``.
        """
        endpoint, ssl_context = self._resolve_endpoint()
        return Docker(url=endpoint.rest_base_url, connector=rest_connector(endpoint, ssl_context=ssl_context))

    def _resolve_endpoint(self) -> tuple[EngineEndpoint, ssl.SSLContext | None]:
        """The engine endpoint and its mTLS client identity, resolved once for every client of the engine."""
        if self._endpoint is None:
            settings = self._settings()
            endpoint = resolve_engine_endpoint(settings.host, tls=settings.tls_verify)
            # mTLS applies only to a remote tcp:// endpoint; a local socket carries no
            # client identity (and must not try to load one).
            remote_mtls = isinstance(endpoint, TcpEndpoint) and settings.tls_verify
            self._endpoint = (endpoint, self._build_ssl_context(settings) if remote_mtls else None)
        return self._endpoint

    async def attach_exec(self, exec_id: str) -> ExecAttachment:
        """Start the engine exec ``exec_id`` attached to its stream.

        An engine refusal raises as an engine error, and a connection or TLS failure before the
        engine answers (the TLS 1.3 alert of an engine that refuses the client's certificate
        after the handshake included) as the engine being unreachable, both
        :class:`SandboxError` with the failure as their cause, as the REST client's own
        connection and TLS failures raise.
        """
        try:
            if self._injected_attach is not None:
                return await self._injected_attach(exec_id)
            endpoint, ssl_context = self._resolve_endpoint()
            return await ExecAttachment.open(endpoint, exec_id, ssl_context=ssl_context)
        except DockerError as exc:
            raise self.engine_error(exc) from exc
        except OSError as exc:
            raise self.connect_error(exc) from exc

    def _build_ssl_context(self, settings: DockerSandboxSettings) -> ssl.SSLContext:
        """The mTLS client identity that speaks the engine control API.

        Loaded from the canonical ``/certs/client`` mount; a load failure names the paths, never their
        contents.
        """
        try:
            context = ssl.create_default_context(cafile=settings.tls_ca_path)
            # Loading a real client identity needs real certs — exercised by the live
            # conformance leg, not the unit gate.
            context.load_cert_chain(  # pragma: no cover
                certfile=settings.tls_cert_path, keyfile=settings.tls_key_path
            )
        except OSError as exc:
            raise SandboxError(
                f"cannot load the Docker engine mTLS client identity from {settings.tls_cert_path!r} / "
                f"{settings.tls_key_path!r} / {settings.tls_ca_path!r}"
            ) from exc
        return context  # pragma: no cover

    def connect_error(self, exc: Exception) -> SandboxError:
        """The typed error of a connection that failed with ``exc``: the daemon is observably gone."""
        self._on_engine_gone()
        return SandboxError(
            f"cannot reach the Docker engine at the configured SANDBOX_DOCKER_HOST {self._settings().host!r} "
            f"({type(exc).__name__})"
        )

    def engine_error(self, exc: DockerError) -> SandboxError:
        """Re-type an engine :class:`DockerError` as a typed :class:`SandboxError`.

        It carries the engine's own status and message (never any ``spec.env`` value — the engine
        message describes the API failure, not the credential channel). A connection-level status is
        also the daemon gone.
        """
        if exc.status == ENGINE_UNREACHABLE_STATUS:
            self._on_engine_gone()
        return SandboxError(f"docker engine error [{exc.status}]: {exc.message}")

    @contextlib.asynccontextmanager
    async def typed_errors(self) -> AsyncIterator[None]:
        """Raise an engine error or a connection failure of the block as a typed :class:`SandboxError`."""
        try:
            yield
        except DockerError as exc:
            raise self.engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self.connect_error(exc) from exc


@contextlib.asynccontextmanager
async def engine_response(docker: Any, path: str, method: str = "GET", **request: Any) -> AsyncIterator[Any]:
    """The engine's response to the request ``method`` ``path`` of the REST client ``docker``, released at the end.

    The client's query leaves its response open; a release before the body's end closes the connection.
    """
    async with docker._query(path, method, **request) as response, response:
        yield response
