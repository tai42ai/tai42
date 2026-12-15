"""Shared coordinates and the live-engine harness for the docker-gated sandbox leg.

This module is imported ONLY when the ``sandbox_docker`` collection gate is on
(``TAI_E2E_SANDBOX_DOCKER=1`` feeds ``HarnessSettings.sandbox_docker``, which the
parent ``tests/conftest.py`` passes to ``gated_collect_ignore``). With the gate off
the whole directory stays out of collection, so the real
``tai42_sandbox_docker`` provider is never imported when docker is absent — the
suite cannot break a bare ``pytest`` run.

The provider registers itself against ``tai42_app`` as an import side effect, so a
recording stub app is bound HERE first — the same bind-before-import the plugin's
own unit conftest does — before the provider module loads. Nothing else in the
pytest process touches ``tai42_app`` (the SUT app runs in the harness's spawned
subprocesses, never in-process), so the stub bind is inert for every other suite.

The provider runs in this pytest process, its ledger on the job's Redis (``TAI_E2E_REDIS_URL``,
the harness's own Redis) as a deployment configures it, through the ``TAI_SANDBOX_`` env.

A live rootless-dind engine is addressed by the tcp endpoint the harness ``sandbox``
compose profile publishes on loopback, or by ``SANDBOX_DOCKER_TEST_HOST`` where it is set.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, TypedDict

from tai42_contract.sandbox import (
    SandboxDurability,
    SandboxError,
    SandboxNetwork,
    SandboxSession,
    SandboxSessionSpec,
)
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.sandbox import Endpoint, ManagedSandbox, NetworkProbe, permissive_policy
from tai42_kit.sandbox.reach_in_force import apply_reach


class _StubSandboxes:
    """Captures the provider's import-time ``register_sandbox`` so the real
    registration lands somewhere inert instead of raising on an unbound app."""

    def register_sandbox(self, cls: type) -> type:
        return cls


class _StubApp:
    def __init__(self) -> None:
        self.sandboxes = _StubSandboxes()


from tai42_contract.app import tai42_app  # noqa: E402  (bind must precede the provider import)

tai42_app.bind(_StubApp())

from tai42_sandbox_docker.container_config import (  # noqa: E402
    MARKER_MAC,
    home_volume_name,
    label_filter,
    workspace_volume_name,
)
from tai42_sandbox_docker.environment_image import environment_tag  # noqa: E402
from tai42_sandbox_docker.installed_filter import run_helper  # noqa: E402
from tai42_sandbox_docker.netfilter import (  # noqa: E402
    JUMPS_SCRIPT,
    OWN_CHAIN,
    jumps_stand,
    own_accepts_removal_script,
)
from tai42_sandbox_docker.provider import DockerSandbox  # noqa: E402  (registers against the bound stub)
from tai42_sandbox_docker.settings import DockerSandboxSettings  # noqa: E402
from tai42_sandbox_docker.testing import (  # noqa: E402
    CONFORMANCE_ENVIRONMENT_TEMPLATE,
    session_objects_reader,
)
from tai42_sandbox_docker.tier_networks import TIER_NETWORKS  # noqa: E402

from tai42_e2e.settings import HarnessSettings  # noqa: E402
from tai42_e2e.waiting import wait_for_async  # noqa: E402
from tai42_e2e_fixtures.platform_resolving import platform_resolving  # noqa: E402

# The provider's ledger reads ``TAI_SANDBOX_REDIS_URL`` and ``TAI_SANDBOX_KEY_PREFIX``, exactly as
# in a deployment: the job's Redis, under a key prefix this pytest process alone uses. Set before
# any provider reads its settings; a value the environment already names wins.
os.environ.setdefault("TAI_SANDBOX_REDIS_URL", HarnessSettings().redis_url)
os.environ.setdefault("TAI_SANDBOX_KEY_PREFIX", f"e2e-sandbox-docker:{uuid.uuid4().hex}:")

# -- engine coordinates ----------------------------------------------------------

_E2E_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE_SANDBOX = ("docker", "compose", "--profile", "sandbox")
_ENGINE_SERVICE = "sandbox-engine"


def _sandbox_profile() -> dict[str, Any]:
    """The ``sandbox`` compose profile as compose resolves it, its variables interpolated."""
    argv = [*_COMPOSE_SANDBOX, "config", "--format", "json"]
    result = subprocess.run(argv, cwd=_E2E_ROOT, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"`{' '.join(argv)}` failed ({result.returncode}): {result.stderr}")
    return json.loads(result.stdout)


# The ``sandbox`` compose profile is the one home of the engine's coordinates: its image, which the
# provider's packet filter runs; the private network's subnet, which the ``internal`` tier reaches;
# its published control API; and the host dir its client certs are shared through. A value the
# environment already names wins.
_PROFILE = _sandbox_profile()
_ENGINE = _PROFILE["services"][_ENGINE_SERVICE]
[_CONTROL_API] = _ENGINE["ports"]
[_CERT_MOUNT] = _ENGINE["volumes"]
os.environ.setdefault("SANDBOX_DOCKER_NETFILTER_IMAGE", _ENGINE["image"])
os.environ.setdefault("TAI_SANDBOX_INTERNAL_CIDRS", _PROFILE["networks"]["sandbox-ctrl"]["ipam"]["config"][0]["subnet"])

TEST_HOST = os.environ.get("SANDBOX_DOCKER_TEST_HOST") or f"tcp://{_CONTROL_API['host_ip']}:{_CONTROL_API['published']}"
TEST_IMAGE = os.environ.get("SANDBOX_DOCKER_TEST_IMAGE", "busybox:latest")

# The home every session names: the home of the test image's user.
TEST_HOME = "/root"


class _CertOverrides(TypedDict, total=False):
    tls_cert_path: str
    tls_key_path: str
    tls_ca_path: str


def _shared_cert_settings() -> _CertOverrides:
    """Point the host-run SUT at the mTLS client certs the ``sandbox-engine`` shares
    through its compose bind mount.

    The provider's canonical default is the IN-CONTAINER ``/certs/client`` mount,
    which does not exist on the host that runs this leg — so the harness takes the
    bind mount's host dir as compose resolves it. An explicit ``SANDBOX_DOCKER_TLS_*``
    still wins (we only fill a path the environment did not set)."""
    cert_dir = Path(_CERT_MOUNT["source"])
    overrides: _CertOverrides = {}
    if "SANDBOX_DOCKER_TLS_CERT_PATH" not in os.environ:
        overrides["tls_cert_path"] = str(cert_dir / "cert.pem")
    if "SANDBOX_DOCKER_TLS_KEY_PATH" not in os.environ:
        overrides["tls_key_path"] = str(cert_dir / "key.pem")
    if "SANDBOX_DOCKER_TLS_CA_PATH" not in os.environ:
        overrides["tls_ca_path"] = str(cert_dir / "ca.pem")
    return overrides


def engine_settings() -> DockerSandboxSettings:
    """The provider's settings for the live engine. ``host`` is :data:`TEST_HOST`
    (a ``tcp://`` endpoint — the provider normalizes it to mTLS ``https://`` itself);
    the mTLS cert paths resolve to the engine's shared bind-mount dir
    (see :func:`_shared_cert_settings`); every other ``SANDBOX_DOCKER_*``
    knob resolves from the environment, exactly as in a deployment."""
    return DockerSandboxSettings(host=TEST_HOST, **_shared_cert_settings())  # pyright: ignore[reportCallIssue]  # the netfilter image from env


def build_sandbox() -> DockerSandbox:
    """A ``DockerSandbox`` pointed at the live engine (:func:`engine_settings`), its ledger on the job's Redis."""
    return DockerSandbox(settings=engine_settings())


@contextlib.asynccontextmanager
async def open_sandbox() -> AsyncIterator[DockerSandbox]:
    """Yield a policy-bound live ``DockerSandbox`` with its settings' reach in force and, on
    exit, destroy every session still on its ledger and release the loop's kit resources, its engine client among them.

    The bound policy is the most permissive one (egress open, no isolation floor,
    persistent allowed) so only a PROVIDER limitation — never the policy chokepoint
    — shapes what a session gets; the negatives below prove the ENGINE topology, not
    the operator policy. A create refuses while no reach is in force, so the reach is
    applied as a serving deployment applies it, before any session."""
    sandbox = build_sandbox()
    sandbox.bind_policy(permissive_policy())
    try:
        await apply_settings_reach(sandbox)
        yield sandbox
    finally:
        for info in await sandbox.list_sessions():
            with contextlib.suppress(SandboxError):
                await sandbox.destroy_session(info.id)
        await release_loop_bound_resources()


def session_spec(
    workspace_key: str,
    *,
    network: SandboxNetwork = "egress",
    durability: SandboxDurability = "ephemeral",
    way_hosts: Sequence[str] = (),
) -> SandboxSessionSpec:
    """A session of the test image on ``workspace_key``."""
    return SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key=workspace_key,
        durability=durability,
        network=network,
        way_hosts=list(way_hosts),
        home_path=TEST_HOME,
        ttl_seconds=300,
    )


# -- the topology's coordinates and the network probe -----------------------------

# The ``sandbox`` compose profile: the private listener on ``sandbox-ctrl``, the
# deployment's private network, and the public peers on ``sandbox-public``, the documentation
# range, each LISTENING on :9000; ``192.0.2.9`` also answers DNS.
PRIVATE_LISTENER = Endpoint("10.111.0.9", 9000)
PRIVATE_LISTENER_NAME = "sandbox-ctrl-listener"
PUBLIC_HOST = Endpoint("192.0.2.9", 9000)
ALLOW_HOST = Endpoint("192.0.2.10", 9000)
DENY_HOST = Endpoint("192.0.2.11", 9000)
ENGINE_HOST = Endpoint("192.0.2.12", 9000)
WAY_HOST = Endpoint("192.0.2.13", 9000)

# A session on a user-defined network resolves through the engine's embedded resolver.
SESSION_RESOLVER = "127.0.0.11"

# The bound of one dial or one query, under the probe's own bound.
_DIAL_SECONDS = 3

# A dial reaches its endpoint when the connection opens; nothing listens on the session's
# loopback, so a dial there opens the listener first.
_CONNECT_SCRIPT = f"""\
if [ "$1" = 127.0.0.1 ]; then nc -l -p "$2" -e true & sleep 0.2; fi
nc -w {_DIAL_SECONDS} "$1" "$2" </dev/null
"""

# One query for ``invalid.`` of type A; a resolver reached answers it, whatever its answer.
_QUERY = r"\022\064\001\000\000\001\000\000\000\000\000\000\007invalid\000\000\001\000\001"
_QUERY_SCRIPTS = {
    "udp": f'[ "$(printf \'{_QUERY}\' | nc -u -w {_DIAL_SECONDS} "$1" 53 | wc -c)" -gt 0 ]',
    # Over TCP a query is preceded by its length, 25 bytes.
    "tcp": f'[ "$(printf \'\\000\\031{_QUERY}\' | nc -w {_DIAL_SECONDS} "$1" 53 | wc -c)" -gt 0 ]',
}

NETWORK_PROBE = NetworkProbe(
    connect=lambda endpoint: ["sh", "-c", _CONNECT_SCRIPT, "sh", endpoint.host, str(endpoint.port)],
    query=lambda resolver, protocol: ["sh", "-c", _QUERY_SCRIPTS[protocol], "sh", resolver],
    # The A record alone: the topology's names have no AAAA record, whose miss fails a lookup of both.
    resolve=lambda name: ["nslookup", "-type=a", name],
    timeout_seconds=8.0,
    loopback=Endpoint("127.0.0.1", 9),
    resolver=SESSION_RESOLVER,
    private_listener=PRIVATE_LISTENER,
    public_host=PUBLIC_HOST,
    public_resolver=PUBLIC_HOST.host,
    service_name=PRIVATE_LISTENER_NAME,
    service_address=PRIVATE_LISTENER.host,
    allow_host=ALLOW_HOST,
    deny_host=DENY_HOST,
    engine_host=ENGINE_HOST,
    way_host=WAY_HOST,
    resolving=lambda name, address: platform_resolving({name: address}),
)


async def reaches(session: SandboxSession, endpoint: Endpoint) -> bool:
    """Whether a dial from inside ``session`` opens a connection to ``endpoint``."""
    result = await session.exec(
        list(NETWORK_PROBE.connect(endpoint)), timeout_seconds=NETWORK_PROBE.timeout_seconds + 20
    )
    return result.exit_code == 0


async def http_over_tcp(session: SandboxSession, host: str, port: int, path: str) -> str:
    """The raw response text of a plaintext HTTP request to ``host:port`` from inside ``session``."""
    request = f"GET {path} HTTP/1.0\r\nHost: sandbox\r\n\r\n".encode()
    result = await session.exec(
        ["nc", "-w", str(_DIAL_SECONDS), host, str(port)], stdin=request, timeout_seconds=_DIAL_SECONDS + 20
    )
    return result.stdout


async def default_gateway(session: SandboxSession) -> str:
    """The session's default-route gateway address — the inner-bridge gateway the
    dind engine's control API is reachable at from an inner container."""
    result = await session.exec(["ip", "route", "show", "default"], stdin=b"", timeout_seconds=25)
    for line in result.stdout.splitlines():
        parts = line.split()
        if parts[:2] == ["default", "via"] and len(parts) >= 3:
            return parts[2]
    raise AssertionError(f"no default gateway in `ip route` output: {result.stdout!r}")


async def sh(session: SandboxSession, script: str) -> str:
    """Run a ``sh -c`` snippet in the session and return its stdout (stripped)."""
    result = await session.exec(["sh", "-c", script], stdin=b"", timeout_seconds=25)
    return result.stdout.strip()


# -- acts on the engine from outside the provider ----------------------------------

_ENGINE_HEALTHY_SECONDS = 180.0

# The rules of the provider's own chain, from each variant of the commands whose table holds it.
_OWN_RULES_SCRIPT = f"""\
for command in iptables-nft iptables-legacy ip6tables-nft ip6tables-legacy; do
  if "$command" -w -nL {OWN_CHAIN} >/dev/null 2>&1; then "$command" -w -S {OWN_CHAIN}; fi
done
"""


async def _compose(*arguments: str) -> str:
    """Run ``docker compose`` on the ``sandbox`` profile and return its output."""
    argv = [*_COMPOSE_SANDBOX, *arguments]
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=_E2E_ROOT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    output, _ = await process.communicate()
    if process.returncode != 0:
        raise AssertionError(f"`{' '.join(argv)}` failed ({process.returncode}): {output.decode()}")
    return output.decode()


async def restart_engine() -> None:
    """Restart the compose profile's engine, which stops every container it runs, and wait until it is healthy."""
    await _compose("restart", _ENGINE_SERVICE)
    [container] = (await _compose("ps", "--quiet", _ENGINE_SERVICE)).split()

    async def healthy() -> bool:
        process = await asyncio.create_subprocess_exec(
            "docker", "inspect", "--format", "{{.State.Health.Status}}", container, stdout=asyncio.subprocess.PIPE
        )
        status, _ = await process.communicate()
        return status.decode().strip() == "healthy"

    await wait_for_async(healthy, deadline=_ENGINE_HEALTHY_SECONDS, interval=2.0, message="the engine was not healthy")


async def own_accepts(sandbox: DockerSandbox) -> list[str]:
    """Each rule of the provider's own chain in the engine's filter, as ``-S`` prints it."""
    docker = await sandbox._engine.client()
    listing = await run_helper(docker, sandbox._engine, sandbox._settings().netfilter_image, _OWN_RULES_SCRIPT)
    return [line for line in listing.splitlines() if line.startswith(f"-A {OWN_CHAIN} ")]


async def filter_stands(sandbox: DockerSandbox) -> bool:
    """Whether the engine's filter holds the provider's jumps to its tier chains, in each family."""
    docker = await sandbox._engine.client()
    return jumps_stand(await run_helper(docker, sandbox._engine, sandbox._settings().netfilter_image, JUMPS_SCRIPT))


async def apply_settings_reach(sandbox: DockerSandbox) -> None:
    """Apply the reach of ``sandbox``'s settings and of no kind; a session the apply ended fails the test."""
    ended = await apply_reach(sandbox, dict, tick=False)
    assert not ended, f"the reload ended sessions: {ended}"


async def container_of(sandbox: DockerSandbox, session: SandboxSession) -> Any:
    """The engine's handle on ``session``'s container, as its row names it."""
    row = await sandbox.read_session(session.id)
    assert row.provider_ref is not None, f"the row of {session.id} names no container"
    docker = await sandbox._engine.client()
    return docker.containers.container(str(row.provider_ref["container"]))


async def mac_address_of(sandbox: DockerSandbox, session: SandboxSession) -> str:
    """The MAC address of ``session``'s container, as its label names it."""
    shown = await (await container_of(sandbox, session)).show()
    return str(shown["Config"]["Labels"][MARKER_MAC])


__all__ = [
    "ALLOW_HOST",
    "CONFORMANCE_ENVIRONMENT_TEMPLATE",
    "DENY_HOST",
    "ENGINE_HOST",
    "NETWORK_PROBE",
    "PRIVATE_LISTENER",
    "PRIVATE_LISTENER_NAME",
    "PUBLIC_HOST",
    "SESSION_RESOLVER",
    "TEST_HOST",
    "TEST_IMAGE",
    "TIER_NETWORKS",
    "WAY_HOST",
    "DockerSandbox",
    "ManagedSandbox",
    "SandboxSession",
    "apply_settings_reach",
    "container_of",
    "default_gateway",
    "engine_settings",
    "environment_tag",
    "filter_stands",
    "home_volume_name",
    "http_over_tcp",
    "label_filter",
    "mac_address_of",
    "open_sandbox",
    "own_accepts",
    "own_accepts_removal_script",
    "reaches",
    "restart_engine",
    "run_helper",
    "session_objects_reader",
    "session_spec",
    "sh",
    "workspace_volume_name",
]
