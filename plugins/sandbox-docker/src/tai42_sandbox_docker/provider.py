"""The Docker :class:`~tai42_kit.sandbox.ManagedSandbox` implementation.

Registers the :class:`DockerSandbox` provider as an import side effect. The kit base
owns the durable session ledger, TTL bookkeeping, every verb, the recovery's decisions, and
the session-create policy chokepoint; this module implements only the runtime PRIMITIVES the
base calls — creating and tearing down a session's engine resources, listing the session
containers that still stand and destroying a listed one — plus the neutral-spec → engine-payload mapping.

It drives a REMOTE Docker engine over the Docker Engine API (aiodocker over aiohttp):
it spawns no local process, holds no host socket, and mounts no host path. A session
container is hardened (``no-new-privileges``, all capabilities dropped, unprivileged)
and mounts ONLY its own workspace volume, so it can never read the mTLS client identity
that speaks the engine control API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from typing import TYPE_CHECKING, Any, cast

import aiohttp  # pyright: ignore[reportMissingImports]
from aiodocker import Docker  # pyright: ignore[reportMissingImports]
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SandboxDurability,
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    LABEL_DURABILITY,
    LABEL_SANDBOX,
    LABEL_WORKSPACE,
    LabelledObject,
    ManagedSandbox,
)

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

logger = logging.getLogger(__name__)

# The shared stem of a persistent session's container and durable volume, keyed by
# ``workspace_key`` so two workers on one key converge on ONE container over ONE volume.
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
_NETWORK_MODES = {"none": "none", "egress": "bridge", "internal": INTERNAL_NETWORK}

# The states, as the engine's container list reads them, of a container that still stands: one
# coming up and one that runs.
_STANDING_STATES = frozenset({"created", "running"})

_NANO = 1_000_000_000
_MEBI = 1024 * 1024


def container_name(workspace_key: str) -> str:
    """The deterministic engine container name for ``workspace_key``."""
    return f"{RESOURCE_PREFIX}{workspace_key}"


def volume_name(workspace_key: str) -> str:
    """The deterministic engine volume name for ``workspace_key``."""
    return f"{RESOURCE_PREFIX}{workspace_key}"


def _reject_vm(isolation: str | None) -> None:
    """A ``vm`` floor is above the container boundary this provider can give — reject it loudly.

    Never silently run a weaker tier.
    """
    if isolation == "vm":
        raise SandboxSpecRejectedError(
            "provider offers container isolation; the requested 'vm' isolation floor is above what it can give"
        )


def _workspace_key(spec: SandboxSessionSpec) -> str:
    """The key of a policy-resolved spec, which the kit always sets."""
    if spec.workspace_key is None:
        raise SandboxError("a policy-resolved sandbox spec reached the provider with no workspace_key")
    return spec.workspace_key


def _image(spec: SandboxSessionSpec) -> str:
    """The image a spec runs: this provider runs a spec's image, and refuses a prepared environment it never made."""
    if spec.image is None:
        raise SandboxSpecRejectedError(
            "provider cannot honor prepared_environment: it prepares no environment and runs a spec's image"
        )
    return spec.image


def _reject_home_path(home_path: str | None) -> None:
    """A spec naming a ``home_path`` asks for a second durable disk this provider does not mount — reject it."""
    if home_path is not None:
        raise SandboxSpecRejectedError(
            f"provider cannot honor home_path {home_path!r}: it mounts the one workspace disk and no home disk"
        )


def _network_mode(network: str) -> str:
    mode = _NETWORK_MODES.get(network)
    if mode is None:
        raise SandboxSpecRejectedError(f"provider cannot express the network tier {network!r} on the configured engine")
    return mode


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


def _workspace_mount(spec: SandboxSessionSpec) -> dict[str, Any]:
    """The ONE mount a session gets: its workspace volume at :data:`WORKSPACE_PATH`.

    A persistent session binds the named ``tai-sbx-<key>`` volume; an ephemeral one
    binds an anonymous volume (empty ``Source``) removed with the container. No host
    bind mount of any path is ever produced — the single-workspace-mount isolation
    invariant.
    """
    source = volume_name(_workspace_key(spec)) if spec.durability == "persistent" else ""
    return {"Target": WORKSPACE_PATH, "Source": source, "Type": "volume", "ReadOnly": False}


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
    and the mount set is exactly the one workspace volume. The engine's init is the
    container's main process, reaping what the execs leave behind. A ``spec.env`` value is a
    ``SecretStr`` unwrapped ONLY here at the engine call.
    """
    _reject_vm(spec.isolation)
    _reject_home_path(spec.home_path)
    image = _image(spec)

    host_config: dict[str, Any] = {
        "SecurityOpt": ["no-new-privileges"],
        "CapDrop": ["ALL"],
        "Privileged": False,
        "ReadonlyRootfs": False,
        "NetworkMode": _network_mode(spec.network),
        "Mounts": [_workspace_mount(spec)],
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
        "Env": [f"{key}={value.get_secret_value()}" for key, value in spec.env.items()],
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
        "Labels": {LABEL_SANDBOX: "1", LABEL_DURABILITY: "ephemeral"},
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
    ledger, TTL, reap, and the create-time policy chokepoint. A persistent workspace's
    named volume outlives the session and its reap; only an explicit ``destroy_session``
    removes it, and even then UNFORCED so the engine's "volume in use" guard blocks
    removal while another worker's container still mounts it.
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

    # -- provider primitives -------------------------------------------------

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        settings = self._settings()
        await self._ensure_engine_ready(settings)
        config = build_container_config(
            spec,
            default_cpu=settings.default_cpu,
            default_memory_mb=settings.default_memory_mb,
        )
        docker = await self._engine()
        try:
            if spec.network == "internal":
                await self._ensure_internal_network(docker)
            await self._ensure_image(docker, config["Image"], settings.pull_policy)
            if spec.durability == "persistent":
                await self._ensure_volume(docker, spec)
                container = await self._create_or_adopt(docker, config, _workspace_key(spec))
            else:
                container = await docker.containers.create(config)
                await container.start()
        except DockerError as exc:
            # A runtime API error not already re-typed by a provisioning helper
            # (the ephemeral create/start, an adopt-path start) — surface it loudly.
            raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc
        return DockerSandboxSession(
            sandbox=self,
            session_id=container.id,
            container=container,
            workspace_key=_workspace_key(spec),
            durability=spec.durability,
            base_env=spec.env,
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
        try:
            containers = await docker.containers.list(all="true", filters=_label_filter(f"{LABEL_SANDBOX}=1"))
            for container in containers:
                if LABEL_WORKSPACE in (container["Labels"] or {}) or container["Created"] >= cutoff:
                    continue
                await self._remove_probe_container(container)
        except DockerError as exc:
            raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc

    async def _resolve_deny_ip(self, host: str) -> str:
        """Resolve the engine control host to an IPv4 address off the event loop."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, resolve_ipv4, host)

    async def _probe(self, docker: Any, settings: DockerSandboxSettings, deny_ip: str, deny_port: int) -> None:
        """Create the throwaway probe container, run the two egress checks through it, then force-remove it."""
        await self._ensure_image(docker, settings.readiness_probe_image, settings.pull_policy)
        try:
            container = await docker.containers.create(probe_container_config(settings.readiness_probe_image))
            await container.start()
        except DockerError as exc:
            raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc
        # Wrap the container in a session PURELY to reuse the tested host-side-bounded
        # exec — never through create_session, so no ledger entry and no policy re-entry.
        session = DockerSandboxSession(
            sandbox=self,
            session_id=container.id,
            container=container,
            workspace_key="readiness-probe",
            durability="ephemeral",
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

    async def _create_or_adopt(self, docker: Any, config: dict[str, Any], workspace_key: str) -> Any:
        """Idempotent create for a persistent workspace.

        Adopt an existing container of the same name rather than racing a second one over the shared volume.
        """
        name = container_name(workspace_key)
        existing = await self._get_container(docker, name)
        if existing is not None:
            await self._ensure_running(existing)
            return existing
        try:
            container = await docker.containers.create(config, name=name)
        except DockerError as exc:
            if exc.status == 409:
                # Lost the name race to a concurrent create: adopt the winner.
                container = await docker.containers.get(name)
                await self._ensure_running(container)
                return container
            raise self._engine_error(exc) from exc
        await container.start()
        return container

    async def _get_container(self, docker: Any, name: str) -> Any | None:
        try:
            return await docker.containers.get(name)
        except DockerError as exc:
            if exc.status == 404:
                return None
            raise self._engine_error(exc) from exc

    async def _ensure_running(self, container: Any) -> None:
        info = await container.show()
        if not info.get("State", {}).get("Running", False):
            await container.start()

    async def _ensure_volume(self, docker: Any, spec: SandboxSessionSpec) -> None:
        """Create (or adopt) the durable named volume.

        If the engine cannot provide a named volume the persistent request is REJECTED — never downgraded
        to ephemeral.
        """
        name = volume_name(_workspace_key(spec))
        try:
            await docker.volumes.get(name)
        except DockerError as exc:
            if exc.status != 404:
                raise self._engine_error(exc) from exc
        else:
            return
        try:
            await docker.volumes.create(
                {
                    "Name": name,
                    "Labels": {
                        LABEL_SANDBOX: "1",
                        LABEL_WORKSPACE: _workspace_key(spec),
                        LABEL_DURABILITY: "persistent",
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
            await docker.networks.create({"Name": INTERNAL_NETWORK, "Internal": True, "Labels": {LABEL_SANDBOX: "1"}})
        except DockerError as exc:
            if exc.status == 409:
                # A concurrent create won the name: adopt it.
                return
            raise self._engine_error(exc) from exc

    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        if not (isinstance(session, DockerSandboxSession)):
            raise AssertionError  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
        docker = await self._engine()
        try:
            await session._container.delete(force=True, v=True)
        except DockerError as exc:
            if not _container_gone(exc):
                raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc

        if session._durability != "persistent" or not remove_workspace:
            return
        try:
            volume = await docker.volumes.get(volume_name(session._workspace_key))
        except DockerError as exc:
            if exc.status == 404:
                return
            raise self._engine_error(exc) from exc
        try:
            # UNFORCED: the engine's own "volume in use" refusal is the cross-worker
            # reference guard — surface it, never retry with force.
            await volume.delete(force=False)
        except DockerError as exc:
            raise self._engine_error(exc) from exc

    async def _list_labelled_objects(self) -> list[LabelledObject]:
        """The session containers that still stand, ``created`` or ``running``; never a volume or a probe container.

        A session container in any other state, as the one list call reads it, no longer stands:
        it is removed by its id there, logged at warning naming its key, and not listed.
        """
        docker = await self._engine()
        try:
            containers = await docker.containers.list(all="true", filters=_label_filter(LABEL_WORKSPACE))
        except DockerError as exc:
            raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc
        listed: list[LabelledObject] = []
        for container in containers:
            labels = container["Labels"] or {}
            obj = LabelledObject(
                workspace_key=labels[LABEL_WORKSPACE],
                durability=cast("SandboxDurability", labels[LABEL_DURABILITY]),
                descriptor=container.id,
            )
            state = container["State"]
            if state in _STANDING_STATES:
                listed.append(obj)
                continue
            await self._destroy_labelled_object(obj)
            logger.warning(
                "removed the session container %s of workspace %s, a compute that no longer stands: its state is %s",
                obj.descriptor,
                obj.workspace_key,
                state,
            )
        return listed

    async def _destroy_labelled_object(self, obj: LabelledObject) -> None:
        """Delete a listed session container with its anonymous volume; a named volume is kept, a gone one a no-op.

        A container another delete is already removing is a gone one.
        """
        docker = await self._engine()
        try:
            await docker.containers.container(obj.descriptor).delete(force=True, v=True)
        except DockerError as exc:
            if not _container_gone(exc):
                raise self._engine_error(exc) from exc
        except (OSError, aiohttp.ClientError) as exc:
            raise self._connect_error(exc) from exc


# Plain call (not decorator) so ``DockerSandbox`` keeps its concrete class type.
tai42_app.sandboxes.register_sandbox(DockerSandbox)
