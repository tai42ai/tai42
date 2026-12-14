"""The Docker :class:`~tai42_kit.sandbox.ManagedSandbox` implementation.

Registers the :class:`DockerSandbox` provider as an import side effect. The kit base
owns the durable session ledger, TTL bookkeeping, every verb, the recovery's decisions, and
the session-create policy chokepoint; this module implements only the runtime PRIMITIVES the
base calls — making and removing a key's two durable volumes, creating and destroying a session's
container, listing the ones that still stand — plus the neutral-spec → engine-payload mapping.

It drives a REMOTE Docker engine over the Docker Engine API (aiodocker over aiohttp):
it spawns no local process, holds no host socket, and mounts no host path. A session
container is hardened (``no-new-privileges``, all capabilities dropped, unprivileged)
and mounts ONLY its own workspace and home volumes, so it can never read the mTLS client
identity that speaks the engine control API.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

import aiohttp  # pyright: ignore[reportMissingImports]
from aiodocker import Docker  # pyright: ignore[reportMissingImports]
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from pydantic import SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxDurability,
    SandboxError,
    SandboxNetwork,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    MARKER_DURABILITY,
    MARKER_ROW,
    MARKER_SANDBOX,
    MARKER_WORKSPACE,
    ComputeMarkers,
    ListedCompute,
    ManagedSandbox,
    ProviderObject,
    ProviderRef,
    image_of,
    remove_fallen_compute,
    workspace_key_of,
)
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_sandbox_docker.attach import ExecAttacher, ExecAttachment
from tai42_sandbox_docker.engine_endpoint import EngineEndpoint, TcpEndpoint, resolve_engine_endpoint, rest_connector
from tai42_sandbox_docker.readiness import (
    PROBE_DIAL_WAIT_SECONDS,
    PROBE_EXEC_TIMEOUT_SECONDS,
    RESOLVER_PORT,
    engine_control_address,
    is_engine_unreachable,
    resolve_ipv4,
    resolver_from_resolv_conf,
)
from tai42_sandbox_docker.sessions import (
    WORKSPACE_PATH,
    DockerSandboxSession,
    engine_error,
)
from tai42_sandbox_docker.settings import DockerSandboxSettings, docker_sandbox_settings

if TYPE_CHECKING:
    from tai42_kit.sandbox import ManagedSandboxSession
    from tai42_kit.sandbox.ledger import SessionRow


# The stem of a persistent session's durable volume names, keyed by ``workspace_key`` so every
# create on one key binds the same two volumes.
RESOURCE_PREFIX = "tai-sbx-"

# The idle command: real work is driven through the exec API, never the container's main
# process, so the command the engine's init starts just sleeps and keeps the session container
# alive.
IDLE_COMMAND = ("sleep", "infinity")

# The isolated inner bridge a ``network="internal"`` session joins — a docker network
# created with the ``internal`` flag has no gateway to the outside.
INTERNAL_NETWORK = "tai-sbx-internal"

# The neutral network tier → engine NetworkMode. ``egress`` joins the engine's default
# NAT'd bridge (the deployment's egress firewall NATs it out); ``internal`` joins an isolated
# bridge with no external routing; ``none`` attaches no network beyond loopback.
_NETWORK_MODES: dict[SandboxNetwork, str] = {"none": "none", "egress": "bridge", "internal": INTERNAL_NETWORK}

# The states, as the engine's container list reads them, of a container that still stands: one
# coming up and one that runs.
_STANDING_STATES = frozenset({"created", "running"})

_NANO = 1_000_000_000
_MEBI = 1024 * 1024


def volume_name(workspace_key: str) -> str:
    """The deterministic engine volume name of ``workspace_key``'s workspace disk."""
    return f"{RESOURCE_PREFIX}{workspace_key}"


def home_volume_name(workspace_key: str) -> str:
    """The deterministic engine volume name of ``workspace_key``'s home disk; a key carries no ``.``."""
    return f"{volume_name(workspace_key)}.home"


def _nanocpus(cpu: float) -> int:
    nanocpus = round(cpu * _NANO)
    if nanocpus <= 0:
        raise SandboxSpecRejectedError(f"cpu cap {cpu!r} is not a positive value the engine can enforce")
    return nanocpus


def _memory_bytes(memory_mb: int) -> int:
    memory_bytes = int(memory_mb) * _MEBI
    if memory_bytes <= 0:
        raise SandboxSpecRejectedError(f"memory_mb cap {memory_mb!r} is not a positive value the engine can enforce")
    return memory_bytes


def _volume_mount(source: str, target: str) -> dict[str, Any]:
    return {"Target": target, "Source": source, "Type": "volume", "ReadOnly": False}


def _disk_mounts(spec: SandboxSessionSpec) -> list[dict[str, Any]]:
    """The mounts a session gets, all its own volumes: no host bind mount of any path is ever produced.

    A persistent session binds its key's two named volumes, the workspace's at
    :data:`WORKSPACE_PATH` and the home's at the spec's ``home_path``. An ephemeral one binds one
    anonymous workspace volume (empty ``Source``) removed with the container; its home is the
    image's own.
    """
    if spec.durability != "persistent":
        return [_volume_mount("", WORKSPACE_PATH)]
    if spec.home_path == WORKSPACE_PATH:
        raise SandboxSpecRejectedError(
            f"provider cannot mount the home disk at home_path {spec.home_path!r}: the workspace disk is mounted there"
        )
    key = workspace_key_of(spec)
    return [_volume_mount(volume_name(key), WORKSPACE_PATH), _volume_mount(home_volume_name(key), spec.home_path)]


def build_container_config(
    spec: SandboxSessionSpec,
    *,
    default_cpu: float | None = None,
    default_memory_mb: int | None = None,
) -> dict[str, Any]:
    """Map a policy-resolved :class:`SandboxSessionSpec` onto the engine ContainerCreate payload, or REJECT it.

    Rejects what the provider cannot enforce.
    Hardening is stamped on EVERY container (``no-new-privileges``, all capabilities
    dropped, never privileged, a writable rootfs only so ``/workspace`` is writable),
    and the mount set is exactly the session's own volumes. The engine's init is the
    container's main process, reaping what the execs leave behind.
    """
    image = image_of(spec)

    host_config: dict[str, Any] = {
        "SecurityOpt": ["no-new-privileges"],
        "CapDrop": ["ALL"],
        "Privileged": False,
        "ReadonlyRootfs": False,
        "NetworkMode": _NETWORK_MODES[spec.network],
        "Mounts": _disk_mounts(spec),
        # The engine's init runs as PID 1 and starts the idle command: it reaps every process
        # reparented to it, as the anchor of each exec's process group and any process an exec
        # leaves behind once it ends.
        "Init": True,
    }

    cpu = spec.cpu if spec.cpu is not None else default_cpu
    if cpu is not None:
        host_config["NanoCpus"] = _nanocpus(cpu)
    memory_mb = spec.memory_mb if spec.memory_mb is not None else default_memory_mb
    if memory_mb is not None:
        host_config["Memory"] = _memory_bytes(memory_mb)

    return {
        "Image": image,
        "Cmd": list(IDLE_COMMAND),
        "WorkingDir": WORKSPACE_PATH,
        "Labels": dict(spec.labels),
        "HostConfig": host_config,
    }


def _container_gone(exc: DockerError) -> bool:
    """Whether a container delete failed because the container is gone or another delete of it is in progress."""
    return exc.status == 404 or (exc.status == 409 and "is already in progress" in exc.message)


def _label_filter(label: str) -> str:
    """The engine list filter selecting resources carrying ``label`` (``name`` or ``name=value``)."""
    return json.dumps({"label": [label]})


# The absolute cwd every readiness-probe exec runs in: the probe image carries no
# ``/workspace`` mount, so the probe's ``cat`` / ``nc`` calls run from the root.
_PROBE_WORKDIR = "/"


def probe_container_config(image: str) -> dict[str, Any]:
    """The ContainerCreate payload for the throwaway egress-tier readiness-probe container.

    Anonymous (no name, so it never collides with a session's deterministic name), an
    idle init driven only by exec, the same hardening posture as a session container
    (``no-new-privileges``, all capabilities dropped, never privileged), on the
    ``egress`` tier the firewall governs, and carrying the reserved sandbox label plus
    the ephemeral durability marker and no workspace key, so the session listing never names
    it and the provider's own sweep removes it once it outlives its probe's bound
    (:meth:`DockerSandbox._sweep_probe_residue`). It mounts no workspace volume — the probe
    needs none.
    """
    return {
        "Image": image,
        "Cmd": list(IDLE_COMMAND),
        "Labels": {MARKER_SANDBOX: "1", MARKER_DURABILITY: "ephemeral"},
        "HostConfig": {
            "SecurityOpt": ["no-new-privileges"],
            "CapDrop": ["ALL"],
            "Privileged": False,
            "NetworkMode": _NETWORK_MODES["egress"],
        },
    }


class DockerSandbox(ManagedSandbox):
    """Docker sandbox provider: per-session containers on a REMOTE engine.

    Implements the kit base's runtime primitives against aiodocker; the base owns the
    ledger, TTL, reap, and the create-time policy chokepoint. A persistent key's two
    named volumes outlive the session, its sleep and its reap; only an explicit
    ``destroy_session`` or ``remove_workspace`` removes them, and even then UNFORCED so the
    engine's "volume in use" guard blocks removal while a container still mounts one.

    A session's create-time env is held by the worker that created it alone, by its container's
    id, and is in no description of the container; the session's ref says that there is one.
    """

    def __init__(
        self,
        *,
        docker: Any | None = None,
        attach: ExecAttacher | None = None,
        settings: DockerSandboxSettings | None = None,
    ) -> None:
        """Store the optional injected ``docker`` client, exec ``attach`` and ``settings`` override.

        The engine is connected to only when first used.
        """
        super().__init__()
        self._injected_client = docker
        self._injected_attach = attach
        self._settings_override = settings
        self._client: Any | None = None
        self._connection: tuple[EngineEndpoint, ssl.SSLContext | None] | None = None
        # Egress-firewall readiness. FALSE until a probe proves the firewall in force;
        # reset to FALSE whenever an engine call observes the daemon gone (see
        # ``_engine_error`` / ``_connect_error``) so the next create re-proves it. The
        # lock funnels a burst of concurrent creates through a SINGLE in-flight probe.
        self._engine_verified = False
        self._probe_lock = asyncio.Lock()
        # The create-time env of each container this worker created with one, by the container's id.
        self._create_envs: dict[str, Mapping[str, SecretStr]] = {}

    def _settings(self) -> DockerSandboxSettings:
        return self._settings_override or docker_sandbox_settings()

    def dispatch_settings(self) -> DockerSandboxSettings:
        """The ``SANDBOX_DOCKER_`` group: its exec default and reap interval are this provider's."""
        return self._settings()

    async def _engine(self) -> Any:
        if self._client is None:
            if self._injected_client is not None:
                self._client = self._injected_client
            else:
                try:
                    self._client = self._create_engine()
                except (OSError, aiohttp.ClientError, DockerError) as exc:
                    raise self._connect_error(exc) from exc
        return self._client

    def _create_engine(self) -> Docker:
        """The aiodocker client of the configured engine, its endpoint and TLS taken from the settings only.

        Every endpoint kind is dialed through the connector the endpoint builds
        (:func:`rest_connector`), so aiodocker never picks a socket from a docker context nor
        builds a TLS context from ``DOCKER_TLS_VERIFY`` / ``DOCKER_CERT_PATH``.
        """
        endpoint, ssl_context = self._engine_connection()
        return Docker(url=endpoint.rest_base_url, connector=rest_connector(endpoint, ssl_context=ssl_context))

    def _engine_connection(self) -> tuple[EngineEndpoint, ssl.SSLContext | None]:
        """The engine endpoint and its mTLS client identity, resolved once for every client of the engine."""
        if self._connection is None:
            settings = self._settings()
            endpoint = resolve_engine_endpoint(settings.host, tls=settings.tls_verify)
            # mTLS applies only to a remote tcp:// endpoint; a local socket carries no
            # client identity (and must not try to load one).
            remote_mtls = isinstance(endpoint, TcpEndpoint) and settings.tls_verify
            self._connection = (endpoint, self._build_ssl_context(settings) if remote_mtls else None)
        return self._connection

    async def _attach_exec(self, exec_id: str) -> ExecAttachment:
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
            endpoint, ssl_context = self._engine_connection()
            return await ExecAttachment.open(endpoint, exec_id, ssl_context=ssl_context)
        except DockerError as exc:
            raise self._engine_error(exc) from exc
        except OSError as exc:
            raise self._connect_error(exc) from exc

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

    def _connect_error(self, exc: Exception) -> SandboxError:
        # The daemon is observably gone: force the next create to re-prove the egress
        # firewall before it hands back a session.
        self._engine_verified = False
        return SandboxError(
            f"cannot reach the Docker engine at the configured SANDBOX_DOCKER_HOST {self._settings().host!r} "
            f"({type(exc).__name__})"
        )

    def _engine_error(self, exc: DockerError) -> SandboxError:
        """Re-type an engine :class:`DockerError` as a typed :class:`SandboxError`.

        A connection-level status ALSO marks the engine unverified, so a disconnect on any engine call
        (create, exec, list, destroy) makes the next create re-prove the egress firewall.
        """
        if is_engine_unreachable(exc.status):
            self._engine_verified = False
        return engine_error(exc)

    @contextlib.asynccontextmanager
    async def _typed_engine_errors(self) -> AsyncIterator[None]:
        """Raise an engine error or a connection failure of the block as a typed :class:`SandboxError`."""
        try:
            yield
        except DockerError as exc:
            raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc

    # -- provider primitives -------------------------------------------------

    async def capabilities(self) -> ProviderCapabilities:
        """Every network tier, container isolation, the resource caps and a create-time env; no prepared environment."""
        return ProviderCapabilities(
            tiers=frozenset(_NETWORK_MODES),
            isolation=frozenset({"none", "container"}),
            caps=True,
            create_env=True,
        )

    async def _ready_engine_for(self, spec: SandboxSessionSpec) -> dict[str, Any]:
        """Ready the engine for a container of ``spec`` and return its config; nothing of the session is made.

        A spec the engine cannot enforce is refused, the egress firewall proven, and the
        network and the image ensured.
        """
        settings = self._settings()
        config = build_container_config(
            spec,
            default_cpu=settings.default_cpu,
            default_memory_mb=settings.default_memory_mb,
        )
        await self._ensure_engine_ready(settings)
        docker = await self._engine()
        async with self._typed_engine_errors():
            if spec.network == "internal":
                await self._ensure_internal_network(docker)
            await self._ensure_image(docker, config["Image"], settings.pull_policy)
        return config

    async def _ensure_disks(self, workspace_key: str, spec: SandboxSessionSpec) -> None:
        """Make the workspace's and the home's volume of ``workspace_key`` where none stand.

        The engine is readied first: a create it would fail leaves no disk without its marker.
        """
        await self._ready_engine_for(spec)
        docker = await self._engine()
        made: list[str] = []
        try:
            async with self._typed_engine_errors():
                for name in (volume_name(workspace_key), home_volume_name(workspace_key)):
                    if not await self._volume_stands(docker, name):
                        made.append(name)
                        await self._create_volume(docker, name, workspace_key)
        except (asyncio.CancelledError, Exception) as failed:
            await finish_after_failure(
                self._remove_volumes(made),
                failed,
                timeout_seconds=self.sandbox_settings().create_timeout_seconds,
                what=f"the removal of the half-made disks of workspace {workspace_key}",
            )

    async def _create_compute(
        self, row: SessionRow, spec: SandboxSessionSpec, way_host_addresses: Sequence[str]
    ) -> ProviderRef:
        config = await self._ready_engine_for(spec)
        markers = ComputeMarkers.of_session(
            workspace_key=row.workspace_key, row_id=row.id, spec=spec, way_hosts=tuple(way_host_addresses)
        )
        config["Labels"] |= markers.as_text()
        docker = await self._engine()
        async with self._typed_engine_errors():
            container = await docker.containers.create(config)
            await container.start()
        ref: ProviderRef = {"container": container.id}
        if spec.env:
            self._create_envs[container.id] = spec.env
            ref["create_env"] = True
        return ref

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        container_id = str(provider_ref["container"])
        docker = await self._engine()
        return DockerSandboxSession(
            sandbox=self,
            session_id=container_id,
            container=docker.containers.container(container_id),
            home_path=row.home_path,
            base_env=self._create_envs.get(container_id) if "create_env" in provider_ref else {},
        )

    # -- egress-firewall readiness gate --------------------------------------

    async def _ensure_engine_ready(self, settings: DockerSandboxSettings) -> None:
        """Prove the engine's egress firewall is in force before a session is created.

        Opt-in; a no-op when disabled or already proven. When enabled, the first create
        — and the first after any observed disconnect — runs ONE egress probe: a burst
        of concurrent creates funnels through the lock so exactly one probe runs, and a
        create that waited behind a successful probe re-reads the flag and skips its own.
        A probe that cannot prove readiness raises loudly; the flag stays False so the
        next create re-probes.
        """
        if not settings.readiness_probe_enabled or self._engine_verified:
            return
        async with self._probe_lock:
            if self._engine_verified:
                return
            await self._run_readiness_probe(settings)
            self._engine_verified = True

    async def _run_readiness_probe(self, settings: DockerSandboxSettings) -> None:
        """Run the egress probe once, bounded by ``readiness_probe_timeout_seconds``.

        Derives the DENY target (the address the engine endpoint is dialled on, resolved
        to an IP) and hands the probe to :meth:`_probe_egress`; on the bound expiring the
        create is refused loudly.
        """
        deny_host, deny_port = engine_control_address(settings.host, tls=settings.tls_verify)
        deny_ip = await self._resolve_deny_ip(deny_host)
        docker = await self._engine()
        await self._sweep_probe_residue(docker, settings)
        try:
            await asyncio.wait_for(
                self._probe(docker, settings, deny_ip, deny_port),
                settings.readiness_probe_timeout_seconds,
            )
        except TimeoutError as exc:
            raise SandboxError(
                "the engine egress-firewall readiness probe did not complete within "
                f"{settings.readiness_probe_timeout_seconds}s: the engine is not provably ready — "
                "refusing to create a session on an unproven engine"
            ) from exc

    async def _sweep_probe_residue(self, docker: Any, settings: DockerSandboxSettings) -> None:
        """Remove this provider's probe containers older than the probe's bound: a live probe is younger.

        A probe container is one carrying the reserved sandbox label and no workspace key.
        """
        cutoff = time.time() - settings.readiness_probe_timeout_seconds
        async with self._typed_engine_errors():
            containers = await docker.containers.list(all="true", filters=_label_filter(f"{MARKER_SANDBOX}=1"))
            for container in containers:
                if MARKER_WORKSPACE in (container["Labels"] or {}) or container["Created"] >= cutoff:
                    continue
                await self._remove_probe_container(container)

    async def _resolve_deny_ip(self, host: str) -> str:
        """Resolve the engine control host to an IPv4 address off the event loop."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, resolve_ipv4, host)

    async def _probe(self, docker: Any, settings: DockerSandboxSettings, deny_ip: str, deny_port: int) -> None:
        """Create the throwaway probe container, run the two egress checks through it, then force-remove it."""
        await self._ensure_image(docker, settings.readiness_probe_image, settings.pull_policy)
        async with self._typed_engine_errors():
            container = await docker.containers.create(probe_container_config(settings.readiness_probe_image))
            await container.start()
        # Wrap the container in a session PURELY to reuse the tested host-side-bounded
        # exec — never through create_session, so no ledger entry and no policy re-entry.
        session = DockerSandboxSession(
            sandbox=self,
            session_id=container.id,
            container=container,
            home_path=_PROBE_WORKDIR,
            base_env={},
        )
        try:
            await self._probe_egress(session, deny_ip, deny_port)
        finally:
            await self._remove_probe_container(container)

    async def _probe_egress(self, session: DockerSandboxSession, deny_ip: str, deny_port: int) -> None:
        """The two egress checks that mirror the e2e teeth.

        The DENY target (the engine control address) must NOT connect from a session, and the ALLOW target
        (the session's own resolver) MUST. A failure of either is a loud refusal — never a vacuous pass.
        """
        resolver = resolver_from_resolv_conf(await self._probe_read_resolv_conf(session))
        if await self._probe_dial(session, deny_ip, deny_port):
            raise SandboxError(
                "the engine egress firewall is not in force: a probe container reached the engine control "
                "address it must drop — refusing to create a session on an unconfined engine"
            )
        if not await self._probe_dial(session, resolver, RESOLVER_PORT):
            raise SandboxError(
                "the engine egress firewall is over-blocking: a probe container could not reach the session "
                "resolver it must leave open — refusing to create a session against a half-installed firewall"
            )

    async def _probe_read_resolv_conf(self, session: DockerSandboxSession) -> str:
        result = await session.exec(
            ["cat", "/etc/resolv.conf"],
            cwd=_PROBE_WORKDIR,
            stdin=b"",
            timeout_seconds=PROBE_EXEC_TIMEOUT_SECONDS,
            output_max_bytes=self.sandbox_settings().exec_output_max_bytes,
        )
        return result.stdout

    async def _probe_dial(self, session: DockerSandboxSession, host: str, port: int) -> bool:
        """Whether a ``nc`` TCP dial from inside the probe container connected to ``host:port``.

        Exit 0 means the socket opened, mirroring the e2e ``tcp_dials``.
        """
        result = await session.exec(
            ["nc", "-w", str(PROBE_DIAL_WAIT_SECONDS), host, str(port)],
            cwd=_PROBE_WORKDIR,
            stdin=b"",
            timeout_seconds=PROBE_EXEC_TIMEOUT_SECONDS,
            output_max_bytes=self.sandbox_settings().exec_output_max_bytes,
        )
        return result.exit_code == 0

    async def _remove_probe_container(self, container: Any) -> None:
        try:
            await container.delete(force=True, v=True)
        except DockerError as exc:
            # Already gone (a concurrent sweep removed it); any other engine error surfaces loudly.
            if exc.status != 404:
                raise self._engine_error(exc) from exc

    async def _volume_stands(self, docker: Any, name: str) -> bool:
        try:
            await docker.volumes.get(name)
        except DockerError as exc:
            if exc.status != 404:
                raise
            return False
        return True

    async def _create_volume(self, docker: Any, name: str, workspace_key: str) -> None:
        """Create the durable volume ``name`` of ``workspace_key``.

        If the engine cannot provide a named volume the persistent request is REJECTED — never downgraded
        to ephemeral.
        """
        try:
            await docker.volumes.create(
                {
                    "Name": name,
                    "Labels": {
                        MARKER_SANDBOX: "1",
                        MARKER_WORKSPACE: workspace_key,
                        MARKER_DURABILITY: "persistent",
                    },
                }
            )
        except DockerError as exc:
            raise SandboxSpecRejectedError(
                f"provider cannot honor a persistent workspace: the engine refused to create the "
                f"durable volume {name!r} ([{exc.status}] {exc.message})"
            ) from exc

    async def _ensure_image(self, docker: Any, image: str, pull_policy: str) -> None:
        try:
            await docker.images.inspect(image)
        except DockerError as exc:
            if exc.status != 404:
                raise self._engine_error(exc) from exc
        else:
            return
        if pull_policy == "never":
            raise SandboxError(
                f"image {image!r} is absent on the engine and pull_policy is 'never' (airgapped): refusing to pull"
            )
        try:
            await docker.images.pull(from_image=image)
        except DockerError as exc:
            raise self._engine_error(exc) from exc

    async def _ensure_internal_network(self, docker: Any) -> None:
        try:
            await docker.networks.get(INTERNAL_NETWORK)
        except DockerError as exc:
            if exc.status != 404:
                raise self._engine_error(exc) from exc
        else:
            return
        try:
            await docker.networks.create({"Name": INTERNAL_NETWORK, "Internal": True, "Labels": {MARKER_SANDBOX: "1"}})
        except DockerError as exc:
            if exc.status == 409:
                # A concurrent create won the name: adopt it.
                return
            raise self._engine_error(exc) from exc

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        """Delete the session's container with its anonymous volume; the named volumes are kept.

        A container gone, or one another delete is already removing, is the act done. Returns
        whether this call deleted it.
        """
        container_id = str(provider_ref["container"])
        docker = await self._engine()
        deleted = True
        async with self._typed_engine_errors():
            try:
                await docker.containers.container(container_id).delete(force=True, v=True)
            except DockerError as exc:
                if not _container_gone(exc):
                    raise
                deleted = False
        self._create_envs.pop(container_id, None)
        return deleted

    async def _remove_disks(self, workspace_key: str) -> None:
        await self._remove_volumes([volume_name(workspace_key), home_volume_name(workspace_key)])

    async def _remove_volumes(self, names: Sequence[str]) -> None:
        """Remove the durable volumes ``names``; one already gone is removed."""
        docker = await self._engine()
        async with self._typed_engine_errors():
            for name in names:
                try:
                    volume = await docker.volumes.get(name)
                    # UNFORCED: the engine's own "volume in use" refusal is the cross-worker
                    # reference guard — surface it, never retry with force.
                    await volume.delete(force=False)
                except DockerError as exc:
                    if exc.status != 404:
                        raise

    async def _list_objects(self) -> list[ProviderObject]:
        """The session containers that still stand, ``created`` or ``running``; never a volume or a probe container.

        A session container in any other state, as the one list call reads it, no longer stands:
        it is removed by its id there, logged at warning naming its key where this call removed it,
        and not listed.
        """
        docker = await self._engine()
        held_envs = set(self._create_envs)
        async with self._typed_engine_errors():
            containers = await docker.containers.list(all="true", filters=_label_filter(MARKER_WORKSPACE))
        listed: list[ProviderObject] = []
        for container in containers:
            labels = container["Labels"] or {}
            ref: ProviderRef = {"container": container.id}
            state = container["State"]
            if state in _STANDING_STATES:
                held_envs.discard(container.id)
                listed.append(
                    ListedCompute(
                        workspace_key=labels[MARKER_WORKSPACE],
                        durability=cast("SandboxDurability", labels[MARKER_DURABILITY]),
                        row_id=labels.get(MARKER_ROW),
                        provider_ref=ref,
                    )
                )
                continue
            await remove_fallen_compute(
                lambda ref=ref: self._destroy_compute(ref),
                owner=f"workspace {labels[MARKER_WORKSPACE]}",
                descriptor=container.id,
                why=f"its state is {state}",
            )
        # A container another worker ended takes its env with it here.
        for container_id in held_envs:
            self._create_envs.pop(container_id, None)
        return listed


# Plain call (not decorator) so ``DockerSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(DockerSandbox)
