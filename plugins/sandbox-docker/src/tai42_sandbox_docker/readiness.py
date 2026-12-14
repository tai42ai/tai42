"""The egress-firewall readiness gate on the session-create path.

The provider proves, before it creates a session's container, that the engine's inner-bridge
egress firewall is in force: :class:`EgressFirewallGate` runs a throwaway probe
container on the egress tier and dials two DERIVED targets — a DENY target the
firewall must drop and an ALLOW target it must leave reachable.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import MARKER_DURABILITY, MARKER_SANDBOX, MARKER_WORKSPACE

from tai42_sandbox_docker.container_config import IDLE_COMMAND, NETWORK_MODES, label_filter
from tai42_sandbox_docker.engine_endpoint import TcpEndpoint, resolve_engine_endpoint
from tai42_sandbox_docker.sessions import DockerSandboxSession

if TYPE_CHECKING:
    from tai42_kit.sandbox import ManagedSandbox

    from tai42_sandbox_docker.engine_connection import EngineConnection
    from tai42_sandbox_docker.settings import DockerSandboxSettings

# Every DNS resolver listens here; the ALLOW target is the probe container's own
# resolver on this port.
RESOLVER_PORT = 53

# ``nc``'s connect-wait: a firewall-DROPPED destination exits nonzero only once this
# elapses, so a drop is distinguishable from an immediate connection refusal.
PROBE_DIAL_WAIT_SECONDS = 4

# The host-side bound on a single probe ``exec`` (resolver read or one dial). The
# whole probe carries its own overall timeout on top of this per-step ceiling.
PROBE_EXEC_TIMEOUT_SECONDS = PROBE_DIAL_WAIT_SECONDS + 20

# The absolute cwd every readiness-probe exec runs in: the probe image carries no
# ``/workspace`` mount, so the probe's ``cat`` / ``nc`` calls run from the root.
_PROBE_WORKDIR = "/"


def engine_control_address(host: str, *, tls: bool) -> tuple[str, int]:
    """The address the provider dials the engine ``SANDBOX_DOCKER_HOST`` ``host`` names, as ``(host, port)``.

    ``tls`` is the provider's mTLS setting, which the endpoint is resolved under. This is the
    readiness DENY target: a session on the egress tier must NOT reach the engine's own
    control address across the firewall. A local-socket endpoint (a unix socket) has no
    network address to probe, so an enabled probe against one is refused loudly, naming the
    setting as written, rather than run against a target that does not exist.
    """
    endpoint = resolve_engine_endpoint(host, tls=tls)
    if not isinstance(endpoint, TcpEndpoint):
        raise SandboxError(
            "the egress-firewall readiness probe needs a network engine endpoint to derive its deny "
            f"target, but SANDBOX_DOCKER_HOST names the local socket {host}"
        )
    return endpoint.address()


def resolve_ipv4(host: str) -> str:
    """Resolve ``host`` to one IPv4 address for the deny-target dial.

    The probe hands the SESSION an address, not a name: an inner egress container does
    not share the app's DNS view of the control network, so the app resolves the
    engine host here. A host that resolves to no address is a loud refusal, never a
    silent skip.
    """
    try:
        infos = socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SandboxError(
            f"cannot resolve the engine host {host!r} to an address for the readiness-probe deny target"
        ) from exc
    for info in infos:
        return str(info[4][0])
    raise SandboxError(f"the engine host {host!r} resolved to no address for the readiness-probe deny target")


def resolver_from_resolv_conf(resolv_conf: str) -> str:
    """The probe container's own DNS resolver — the first ``nameserver`` in its ``/etc/resolv.conf``.

    The readiness ALLOW target. On the rootless-dind engine this address sits inside the private range the firewall
    drops and stays reachable only because the firewall accepts the daemon's own subnets
    above those drops, so a reachable resolver is a statement about that ordering. A
    resolv.conf carrying no nameserver cannot yield a sound allow target, so the probe
    refuses loudly rather than probe a target it could not derive.
    """
    for line in resolv_conf.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "nameserver":
            return fields[1]
    raise SandboxError(
        "cannot derive the readiness-probe allow target: the probe container's /etc/resolv.conf carries no nameserver"
    )


def probe_container_config(image: str) -> dict[str, Any]:
    """The ContainerCreate payload for the throwaway egress-tier readiness-probe container.

    Anonymous (no name, so it never collides with a session's deterministic name), an
    idle init driven only by exec, the same hardening posture as a session container
    (``no-new-privileges``, all capabilities dropped, never privileged), on the
    ``egress`` tier the firewall governs, and carrying the reserved sandbox label plus
    the ephemeral durability marker and no workspace key, so the session listing never names
    it and the gate's own sweep removes it once it outlives its probe's bound
    (:meth:`EgressFirewallGate._sweep_residue`). It mounts no workspace volume — the probe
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
            "NetworkMode": NETWORK_MODES["egress"],
        },
    }


class EgressFirewallGate:
    """The proof that the egress firewall of ``engine`` is in force, asked for before a session's container is made.

    It holds until ``engine`` observes the daemon gone; the next create then proves it anew.
    """

    def __init__(
        self,
        sandbox: ManagedSandbox,
        engine: EngineConnection,
        *,
        ensure_image: Callable[[Any, str, str], Awaitable[None]],
    ) -> None:
        """Gate the creates of ``sandbox`` on ``engine``.

        ``ensure_image`` puts an image on the engine, given its client, the image and the pull policy.
        """
        self._sandbox = sandbox
        self._engine = engine
        self._ensure_image = ensure_image
        self._proven = False
        # Funnels a burst of concurrent creates through a SINGLE in-flight probe.
        self._probe_lock = asyncio.Lock()
        engine.on_unreachable(self._forget_proof)

    def _forget_proof(self) -> None:
        self._proven = False

    async def ensure_in_force(self, settings: DockerSandboxSettings) -> None:
        """Prove the engine's egress firewall is in force before a session is created.

        Opt-in; a no-op when disabled or already proven. When enabled, the first create
        — and the first after any observed disconnect — runs ONE egress probe: a burst
        of concurrent creates funnels through the lock so exactly one probe runs, and a
        create that waited behind a successful probe re-reads the flag and skips its own.
        A probe that cannot prove readiness raises loudly; the flag stays False so the
        next create re-probes.
        """
        if not settings.readiness_probe_enabled or self._proven:
            return
        async with self._probe_lock:
            if self._proven:
                return
            await self._run_probe(settings)
            self._proven = True

    async def _run_probe(self, settings: DockerSandboxSettings) -> None:
        """Run the egress probe once, bounded by ``readiness_probe_timeout_seconds``.

        Derives the DENY target (the address the engine endpoint is dialled on, resolved
        to an IP) and hands the probe to :meth:`_probe_egress`; on the bound expiring the
        create is refused loudly.
        """
        deny_host, deny_port = engine_control_address(settings.host, tls=settings.tls_verify)
        deny_ip = await self._resolve_deny_ip(deny_host)
        docker = await self._engine.client()
        await self._sweep_residue(docker, settings)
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

    async def _sweep_residue(self, docker: Any, settings: DockerSandboxSettings) -> None:
        """Remove this provider's probe containers older than the probe's bound: a live probe is younger.

        A probe container is one carrying the reserved sandbox label and no workspace key.
        """
        cutoff = time.time() - settings.readiness_probe_timeout_seconds
        async with self._engine.typed_errors():
            containers = await docker.containers.list(all="true", filters=label_filter(f"{MARKER_SANDBOX}=1"))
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
        async with self._engine.typed_errors():
            container = await docker.containers.create(probe_container_config(settings.readiness_probe_image))
            await container.start()
        # Wrap the container in a session PURELY to reuse the tested host-side-bounded
        # exec — never through create_session, so no ledger entry and no policy re-entry.
        session = DockerSandboxSession(
            sandbox=self._sandbox,
            engine=self._engine,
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
            output_max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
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
            output_max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
        )
        return result.exit_code == 0

    async def _remove_probe_container(self, container: Any) -> None:
        try:
            await container.delete(force=True, v=True)
        except DockerError as exc:
            # Already gone (a concurrent sweep removed it); any other engine error surfaces loudly.
            if exc.status != 404:
                raise self._engine.engine_error(exc) from exc
