"""Shared coordinates and the live-engine harness for the docker-gated sandbox leg.

This module is imported ONLY when the ``sandbox_docker`` collection gate is on
(``TAI_E2E_SANDBOX_DOCKER=1`` feeds ``HarnessSettings.sandbox_docker``). With the gate off
the whole directory stays out of collection, so the real
``tai42_sandbox_docker`` provider is never imported when docker is absent — the
suite cannot break a bare ``pytest`` run.

The provider registers itself on ``tai42_app`` as its package is imported, so a stub
app is bound for that import alone.

The provider runs in this pytest process, its ledger on the job's Redis (``TAI_E2E_REDIS_URL``,
the harness's own Redis) as a deployment configures it, through the ``TAI_SANDBOX_`` env.

A live rootless-dind engine is addressed by the tcp endpoint the harness ``sandbox``
compose profile publishes on loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import uuid
from collections.abc import AsyncIterator, Iterable, Sequence
from typing import Any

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

from tai42_e2e.sandbox_engine import (
    COMPOSE_SANDBOX,
    E2E_DIR,
    ENGINE_SERVICE,
    engine_provider_env,
    sandbox_profile,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.platform_resolving import platform_resolving
from tai42_e2e_fixtures.sandbox_registration import sandbox_registration_taken

with sandbox_registration_taken():
    from tai42_sandbox_docker.container_config import (
        MARKER_MAC,
        home_volume_name,
        label_filter,
        workspace_volume_name,
    )
    from tai42_sandbox_docker.environment_image import environment_tag
    from tai42_sandbox_docker.installed_filter import run_helper
    from tai42_sandbox_docker.netfilter import (
        BRIDGE_CHAIN,
        HOST_OWN_CHAIN,
        JUMPS_SCRIPT,
        OWN_CHAIN,
        jumps_stand,
        own_accepts_removal_script,
    )
    from tai42_sandbox_docker.provider import DockerSandbox
    from tai42_sandbox_docker.settings import DockerSandboxSettings
    from tai42_sandbox_docker.testing import (
        CONFORMANCE_ENVIRONMENT_TEMPLATE,
        session_objects_reader,
    )
    from tai42_sandbox_docker.tier_networks import TIER_NETWORKS

# The provider's ledger reads ``TAI_SANDBOX_REDIS_URL`` and ``TAI_SANDBOX_KEY_PREFIX``, exactly as
# in a deployment: the job's Redis, under a key prefix this pytest process alone uses. Set before
# any provider reads its settings; a value the environment already names wins.
os.environ.setdefault("TAI_SANDBOX_REDIS_URL", HarnessSettings().redis_url)
os.environ.setdefault("TAI_SANDBOX_KEY_PREFIX", f"e2e-sandbox-docker:{uuid.uuid4().hex}:")

# -- engine coordinates ----------------------------------------------------------

# The ``sandbox`` compose profile is the one home of the engine's coordinates, which the provider's
# settings name, and of the private network's subnet, which the ``internal`` tier reaches.
_PROFILE = sandbox_profile()
_SERVICES = _PROFILE["services"]
os.environ.update(engine_provider_env(_PROFILE))
os.environ["TAI_SANDBOX_INTERNAL_CIDRS"] = _PROFILE["networks"]["sandbox-ctrl"]["ipam"]["config"][0]["subnet"]

# Pinned by digest so the session base cannot float across a pull; the inner engine pulls it
# itself, so it names the Docker Hub mirror.
TEST_IMAGE = (
    "mirror.gcr.io/library/busybox:1.38@sha256:850f8d5ddea5167d5818f023fbbf809d9dcffc9d3c844e597e26b27b401ab7d5"
)

# The home every session names: the home of the test image's user.
TEST_HOME = "/root"


def engine_settings() -> DockerSandboxSettings:
    """The provider's settings for the live engine, read from the environment as in a deployment."""
    return DockerSandboxSettings()  # pyright: ignore[reportCallIssue]  # the required fields come from the env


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

# The ``sandbox`` compose profile is the one home of the topology's addresses and ports: the
# private listener on ``sandbox-ctrl``, the deployment's private network, and the public peers on
# ``sandbox-public``; the public host also answers DNS.
PRIVATE_LISTENER_NAME = "sandbox-ctrl-listener"
_LISTENER = _SERVICES[PRIVATE_LISTENER_NAME]
_PEERS = _SERVICES["sandbox-public-peers"]
_PEER_PORT = int(_PEERS["environment"]["LISTEN_PORT"])


def _peer(role: str) -> Endpoint:
    """The public peer of ``role``, as the peers' environment names its address."""
    return Endpoint(_PEERS["environment"][f"{role}_ADDRESS"], _PEER_PORT)


PRIVATE_LISTENER = Endpoint(
    _LISTENER["networks"]["sandbox-ctrl"]["ipv4_address"], int(_LISTENER["environment"]["LISTEN_PORT"])
)
PUBLIC_HOST = Endpoint(_PEERS["networks"]["sandbox-public"]["ipv4_address"], _PEER_PORT)
ALLOW_HOST = _peer("ALLOW")
DENY_HOST = _peer("DENY")
ENGINE_HOST = _peer("ENGINE")
WAY_HOST = _peer("WAY")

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

# A server at the session's address on its tier's bridge. ``httpd`` listens before it leaves for the background,
# where it takes every connection and holds none of the command's output.
_LISTEN_SCRIPT = """\
address=$(ip -4 -o addr show scope global | awk '{split($4, a, "/"); print a[1]; exit}')
httpd -p "$address:$1" && echo "$address"
"""

NETWORK_PROBE = NetworkProbe(
    connect=lambda endpoint: ["sh", "-c", _CONNECT_SCRIPT, "sh", endpoint.host, str(endpoint.port)],
    query=lambda resolver, protocol: ["sh", "-c", _QUERY_SCRIPTS[protocol], "sh", resolver],
    # The A record alone: the topology's names have no AAAA record, whose miss fails a lookup of both.
    resolve=lambda name: ["nslookup", "-type=a", name],
    listen=lambda port: ["sh", "-c", _LISTEN_SCRIPT, "sh", str(port)],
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


async def listens(session: SandboxSession, port: int) -> Endpoint:
    """Where ``session`` takes connections to ``port`` from now on: its own address on its tier's bridge."""
    started = await session.exec(list(NETWORK_PROBE.listen(port)), timeout_seconds=NETWORK_PROBE.timeout_seconds + 20)
    assert started.exit_code == 0, started
    return Endpoint(started.stdout.strip(), port)


async def default_gateway(session: SandboxSession) -> str:
    """The session's default-route gateway address: the engine's own address on the session's network."""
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

# The rules of the provider's accepts' chains, from each variant of the commands whose table holds them.
_OWN_RULES_SCRIPT = f"""\
for command in iptables-nft iptables-legacy ip6tables-nft ip6tables-legacy; do
  for chain in {OWN_CHAIN} {HOST_OWN_CHAIN}; do
    if "$command" -w -nL "$chain" >/dev/null 2>&1; then "$command" -w -S "$chain"; fi
  done
done
"""

# Lists the bridge family's chain, which holds one drop per tier bridge, each rule with its packet count.
_BRIDGE_DROPS_SCRIPT = f"ebtables-nft -t filter -L {BRIDGE_CHAIN} --Lc"
_BRIDGE_DROP = re.compile(r"^--logical-in (\S+) -j DROP , pcnt = (\d+) ", re.MULTILINE)


async def _compose(*arguments: str) -> str:
    """Run ``docker compose`` on the ``sandbox`` profile and return its output."""
    argv = [*COMPOSE_SANDBOX, *arguments]
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=E2E_DIR, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    output, _ = await process.communicate()
    if process.returncode != 0:
        raise AssertionError(f"`{' '.join(argv)}` failed ({process.returncode}): {output.decode()}")
    return output.decode()


async def restart_engine() -> None:
    """Restart the compose profile's engine, which stops every container it runs, and wait until it is healthy."""
    await _compose("restart", ENGINE_SERVICE)
    [container] = (await _compose("ps", "--quiet", ENGINE_SERVICE)).split()

    async def healthy() -> bool:
        process = await asyncio.create_subprocess_exec(
            "docker", "inspect", "--format", "{{.State.Health.Status}}", container, stdout=asyncio.subprocess.PIPE
        )
        status, _ = await process.communicate()
        return status.decode().strip() == "healthy"

    await wait_for_async(healthy, deadline=_ENGINE_HEALTHY_SECONDS, interval=2.0, message="the engine was not healthy")


async def own_accepts(sandbox: DockerSandbox) -> list[str]:
    """Each rule of the provider's accepts' chains in the engine's filter, as ``-S`` prints it."""
    docker = await sandbox._engine.client()
    listing = await run_helper(docker, sandbox._engine, sandbox._settings().netfilter_image, _OWN_RULES_SCRIPT)
    return [line for line in listing.splitlines() if line.startswith((f"-A {OWN_CHAIN} ", f"-A {HOST_OWN_CHAIN} "))]


async def bridge_drops(sandbox: DockerSandbox) -> dict[str, int]:
    """The frames dropped between two ports of each bridge the engine's bridge chain names."""
    docker = await sandbox._engine.client()
    listing = await run_helper(docker, sandbox._engine, sandbox._settings().netfilter_image, _BRIDGE_DROPS_SCRIPT)
    return {bridge: int(packets) for bridge, packets in _BRIDGE_DROP.findall(listing)}


async def bridge_subnets(sandbox: DockerSandbox, tiers: Iterable[SandboxNetwork]) -> list[str]:
    """The subnets of the networks of ``tiers``, each of which a session was created on."""
    docker = await sandbox._engine.client()
    networks = [await (await docker.networks.get(TIER_NETWORKS[tier].name)).show() for tier in dict.fromkeys(tiers)]
    return [config["Subnet"] for network in networks for config in network["IPAM"]["Config"]]


async def filter_stands(sandbox: DockerSandbox) -> bool:
    """Whether the engine's filter stands, by the provider's own reading of it."""
    docker = await sandbox._engine.client()
    return jumps_stand(await run_helper(docker, sandbox._engine, sandbox._settings().netfilter_image, JUMPS_SCRIPT))


async def apply_settings_reach(sandbox: DockerSandbox) -> None:
    """Apply the reach of ``sandbox``'s settings and of no kind; a session the apply ended fails the test."""
    ended = await apply_reach(sandbox, dict)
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
    "TEST_IMAGE",
    "TIER_NETWORKS",
    "WAY_HOST",
    "DockerSandbox",
    "ManagedSandbox",
    "SandboxSession",
    "apply_settings_reach",
    "bridge_drops",
    "bridge_subnets",
    "container_of",
    "default_gateway",
    "engine_settings",
    "environment_tag",
    "filter_stands",
    "home_volume_name",
    "label_filter",
    "listens",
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
