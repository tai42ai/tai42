"""The provider's connection to its Docker engine: the REST client, the attach of an exec, and their errors, typed.

Both clients dial the one endpoint the settings name, under the one mTLS client identity. Every
engine error and connection failure leaves here as a :class:`SandboxError`, and one that shows
the daemon gone is told to whoever holds a fact that is true only while the daemon stays.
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

from tai42_sandbox_docker.attach import ExecAttacher, ExecAttachment
from tai42_sandbox_docker.engine_endpoint import EngineEndpoint, TcpEndpoint, resolve_engine_endpoint, rest_connector
from tai42_sandbox_docker.settings import DockerSandboxSettings

# aiodocker re-types an aiohttp connection failure raised mid-request as a
# ``DockerError`` with this status; it is the observable that the engine daemon went away.
ENGINE_UNREACHABLE_STATUS = 900


def engine_error(exc: DockerError) -> SandboxError:
    """Wrap an engine :class:`DockerError` as a typed :class:`SandboxError`.

    Carries the engine's own status and message (never any ``spec.env`` value — the
    engine message describes the API failure, not the credential channel).
    """
    return SandboxError(f"docker engine error [{exc.status}]: {exc.message}")


class EngineConnection:
    """The connection to the engine the settings name, made only when first used."""

    def __init__(
        self,
        settings: Callable[[], DockerSandboxSettings],
        *,
        docker: Any | None = None,
        attach: ExecAttacher | None = None,
    ) -> None:
        """Connect as ``settings`` reads; ``docker`` and ``attach`` stand in for the REST client and the exec attach."""
        self._settings = settings
        self._injected_attach = attach
        self._client = docker
        self._endpoint: tuple[EngineEndpoint, ssl.SSLContext | None] | None = None
        self._unreachable_listeners: list[Callable[[], None]] = []

    def on_unreachable(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` each time a call to the engine, on either client, observes the daemon gone."""
        self._unreachable_listeners.append(listener)

    def _tell_unreachable(self) -> None:
        for listener in self._unreachable_listeners:
            listener()

    async def client(self) -> Any:
        """The REST client of the engine, one for the life of the connection."""
        if self._client is None:
            try:
                self._client = self._create_client()
            except (OSError, aiohttp.ClientError, DockerError) as exc:
                raise self.connect_error(exc) from exc
        return self._client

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
        self._tell_unreachable()
        return SandboxError(
            f"cannot reach the Docker engine at the configured SANDBOX_DOCKER_HOST {self._settings().host!r} "
            f"({type(exc).__name__})"
        )

    def engine_error(self, exc: DockerError) -> SandboxError:
        """Re-type an engine :class:`DockerError` as a typed :class:`SandboxError`.

        A connection-level status, on any engine call (create, exec, list, destroy), is ALSO told as the
        daemon gone.
        """
        if exc.status == ENGINE_UNREACHABLE_STATUS:
            self._tell_unreachable()
        return engine_error(exc)

    @contextlib.asynccontextmanager
    async def typed_errors(self) -> AsyncIterator[None]:
        """Raise an engine error or a connection failure of the block as a typed :class:`SandboxError`."""
        try:
            yield
        except DockerError as exc:
            raise self.engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self.connect_error(exc) from exc
