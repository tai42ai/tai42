"""A command sandbox is made from the sandbox profile its connector names, on the real docker provider with the
published command image:

- a sharee's sandbox is made on the network tier of the maker's profile, one for all their calls on every replica;
- an edited profile reaches a sandbox at its next wake, its disks kept, and one that is awake keeps its tier;
- a CPU or memory limit, which the engine here cannot hold, is refused as a profile naming it is saved, and as a sandbox
  opens under a profile that carries one;
- a connector naming another profile runs from its next call in that profile's sandbox, the files saved under the
  first staying there;
- a profile unshared from the maker or deleted refuses the next wake and no call before it, and the connector pointed
  at another runs again;
- the connectors under a profile are told before its owner's removal, by name where the administrator may read them and
  counted where not;
- a first start and a call under a named profile are timed beside the same under the default one, each figure a
  property of the case in the run's report.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable, Iterator
from typing import Any, Literal

import pytest
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE

from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.principals import PRINCIPALS_PATH
from tai42_e2e.sandbox_profiles import SANDBOX_PROFILES_PATH, create_sandbox_profile, sandbox_profile_path
from tai42_e2e.seeded_records import seed_sandbox_profile
from tai42_e2e.seeding import ROOT_OWNER_ID, SeededKey
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.timing import timed
from tai42_e2e.topology import Infra

from ._command_support import (
    SHORT_IDLE_SECONDS,
    api_of,
    ask,
    asleep,
    booted_docker_command_stack,
    call_refusal,
    command_body,
    make_connector,
    sandbox_host,
    sandbox_of,
    served,
)

pytestmark = [
    pytest.mark.needs(
        "kind:connectors", "kind:identity", "mutable", "store", "topology:replicas", "process", "helper:docker-engine"
    ),
    pytest.mark.timeout(900),
]

_KEPT = ("~/kept.txt", "/workspace/kept.txt")

#: How many people's first starts, and how many calls, each figure is the median of.
_TIMED_STARTS = 3
_TIMED_CALLS = 10


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_command_stack(infra, tmp_path_factory.mktemp("profile-docker"))


# -- helpers ---------------------------------------------------------------------------------------


async def _connect(stack: TaiStack, key: SeededKey, connector: str, name: str) -> None:
    """Connect ``key``'s principal to the connector ``name`` and wait until it is served."""
    await start_connect(api_of(stack, key), connector, way="connect")
    await served(stack, f"{name}__where", key.token)


async def _connected(
    stack: TaiStack, uniq: Callable[[str], str], maker: SeededKey, profile: str | None
) -> tuple[str, str]:
    """A connector of ``maker``'s under ``profile``, connected by them: its id and its name."""
    name = uniq("cmd")
    connector = await make_connector(api_of(stack, maker), command_body(name, sandbox_profile=profile))
    await _connect(stack, maker, connector, name)
    return connector, name


async def _host(stack: TaiStack, name: str, key: SeededKey, *, port: int | None = None) -> str:
    """The host the server of the connector ``name`` runs on for ``key``'s principal."""
    return str((await ask(stack, f"{name}__where", key.token, replica_port=port))["host"])


async def _tier(person: str, profile: str) -> str:
    """The engine network, one per tier, the sandbox is on."""
    container = await sandbox_of(person, profile)
    assert container is not None, f"{person} has no sandbox under {profile}"
    return container["HostConfig"]["NetworkMode"]


async def _keep(stack: TaiStack, name: str, key: SeededKey) -> None:
    for path in _KEPT:
        await ask(stack, f"{name}__write", key.token, path=path, text="kept")


async def _kept(stack: TaiStack, name: str, key: SeededKey) -> list[Any]:
    """What the sandbox holds of the files :func:`_keep` writes."""
    return [(await ask(stack, f"{name}__read", key.token, path=path))["text"] for path in _KEPT]


# -- what a sandbox is made from -------------------------------------------------------------------


async def test_a_sharee_s_sandbox_is_made_from_the_maker_s_profile_and_serves_every_call(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    profile = await create_sandbox_profile(
        stack.api(), uniq, shared_with=[maker.owner_id], network="none", idle_seconds=600
    )
    connector, name = await _connected(stack, uniq, maker, profile)
    await api_of(stack, maker).post(f"/api/connectors/{connector}/share", json={"with": [sharee.owner_id]})
    assert await refusal_of(api_of(stack, sharee), "GET", sandbox_profile_path(profile)) == (
        404,
        out_of_reach("sandbox profile", profile),
    )

    await _connect(stack, sharee, connector, name)
    await served(stack, f"{name}__where", sharee.token, port=stack.port_b)

    assert await _tier(sharee.owner_id, profile) == "tai-sbx-none"
    host = await sandbox_host(sharee.owner_id, profile)
    assert host != await sandbox_host(maker.owner_id, profile)
    for port in (stack.port_a, stack.port_b, stack.port_a, stack.port_b):
        assert await _host(stack, name, sharee, port=port) == host
    assert await sandbox_of(sharee.owner_id, DEFAULT_SANDBOX_PROFILE) is None


async def test_an_edited_profile_reaches_a_sandbox_at_its_next_wake_with_its_disks(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, maker = stack.api(), person_key(stack, uniq)
    profile = await create_sandbox_profile(
        root, uniq, shared_with=[maker.owner_id], network="none", idle_seconds=SHORT_IDLE_SECONDS
    )
    _connector, name = await _connected(stack, uniq, maker, profile)
    await _keep(stack, name, maker)
    before = await _host(stack, name, maker)

    await root.put(sandbox_profile_path(profile), json={"network": "egress"})

    assert await _host(stack, name, maker) == before
    assert await _tier(maker.owner_id, profile) == "tai-sbx-none"
    await asleep(maker.owner_id, profile)
    assert await _host(stack, name, maker) != before
    assert await _tier(maker.owner_id, profile) == "tai-sbx-egress"
    assert await _kept(stack, name, maker) == ["kept", "kept"]


async def test_a_connector_naming_another_profile_runs_from_its_next_call_in_that_profile_s_sandbox(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    first, second = [
        await create_sandbox_profile(stack.api(), uniq, shared_with=[maker.owner_id], idle_seconds=600)
        for _ in range(2)
    ]
    connector, name = await _connected(stack, uniq, maker, first)
    await _keep(stack, name, maker)

    async def point_at(profile: str) -> None:
        await api_of(stack, maker).put(f"/api/connectors/{connector}", json={"sandbox_profile": profile})
        await served(stack, f"{name}__where", maker.token)

    await point_at(second)
    # The edit alone starts nothing.
    assert await sandbox_of(maker.owner_id, second) is None
    assert await _host(stack, name, maker) == await sandbox_host(maker.owner_id, second)
    assert await _kept(stack, name, maker) == [None, None]

    await point_at(first)
    assert await _host(stack, name, maker) == await sandbox_host(maker.owner_id, first)
    assert await _kept(stack, name, maker) == ["kept", "kept"]


# -- a limit the engine cannot hold ----------------------------------------------------------------


async def test_a_cap_the_engine_cannot_hold_is_refused_at_the_save_and_at_the_open(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, maker = stack.api(), person_key(stack, uniq)
    both = "the Docker engine cannot enforce cpu 0.5 (CPUCfsQuota false), memory_mb 256 (MemoryLimit false)"
    body = {"name": uniq("capped"), "idle_seconds": 600, "cpu": 0.5, "memory_mb": 256}
    assert await root.post(SANDBOX_PROFILES_PATH, json=body, expect=400) == {"error": both}
    capless = await create_sandbox_profile(root, uniq, shared_with=[maker.owner_id], idle_seconds=600)
    assert await root.put(sandbox_profile_path(capless), json={"memory_mb": 256}, expect=400) == {
        "error": "the Docker engine cannot enforce memory_mb 256 (MemoryLimit false)"
    }

    # Written past the save, as a restored backup writes one.
    capped = uniq("restored")
    seed_sandbox_profile(stack, capped, owner=maker.owner_id, idle_seconds=600, cpu=0.5, memory_mb=256)
    connector, name = await _connected(stack, uniq, maker, capless)
    await api_of(stack, maker).put(f"/api/connectors/{connector}", json={"sandbox_profile": capped})
    await served(stack, f"{name}__where", maker.token)
    assert both in await call_refusal(stack, f"{name}__where", maker.token)
    assert await sandbox_of(maker.owner_id, capped) is None

    await root.put(sandbox_profile_path(capped), json={"cpu": None, "memory_mb": None})
    assert await _host(stack, name, maker) == await sandbox_host(maker.owner_id, capped)


# -- a profile out of the maker's use --------------------------------------------------------------


@pytest.mark.parametrize(
    ("taken", "refusal"), [("unshared", "is not yours or does not exist"), ("deleted", "does not exist (deleted)")]
)
async def test_a_profile_its_maker_may_not_use_refuses_the_next_wake_and_no_call_before_it(
    stack: TaiStack, uniq: Callable[[str], str], taken: Literal["unshared", "deleted"], refusal: str
) -> None:
    root, maker = stack.api(), person_key(stack, uniq)
    profile = await create_sandbox_profile(root, uniq, shared_with=[maker.owner_id], idle_seconds=SHORT_IDLE_SECONDS)
    connector, name = await _connected(stack, uniq, maker, profile)
    before = await _host(stack, name, maker)

    if taken == "unshared":
        await root.post(sandbox_profile_path(profile, "/unshare"))
    else:
        await root.delete(sandbox_profile_path(profile))

    assert await _host(stack, name, maker) == before
    await asleep(maker.owner_id, profile)
    assert f"sandbox profile {profile} {refusal}" in await call_refusal(stack, f"{name}__where", maker.token)
    assert await sandbox_of(maker.owner_id, profile) is None

    await api_of(stack, maker).put(f"/api/connectors/{connector}", json={"sandbox_profile": None})
    await served(stack, f"{name}__where", maker.token)
    assert await _host(stack, name, maker) == await sandbox_host(maker.owner_id, DEFAULT_SANDBOX_PROFILE)


async def test_a_profile_s_connectors_are_told_before_its_owner_s_removal(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    holder, maker, profile = person_key(stack, uniq), person_key(stack, uniq), uniq("held")
    seed_sandbox_profile(stack, profile, owner=holder.owner_id, idle_seconds=600)
    await api_of(stack, holder).post(sandbox_profile_path(profile, "/share"), json={"with": [maker.owner_id]})
    read, unread = uniq("read"), uniq("unread")
    for name, shared_with in ((read, [ROOT_OWNER_ID]), (unread, None)):
        body = command_body(name, sandbox_profile=profile, **{"with": shared_with})
        await make_connector(api_of(stack, maker), body)

    reading = await stack.api().get(f"{PRINCIPALS_PATH}/{holder.owner_id}/end")

    (used,) = reading["used_by_others"]
    assert (used["noun"], used["name"]) == ("sandbox profile", profile), used
    assert sorted(use["summary"] for use in used["holders"]) == sorted(
        [f"connector 'Server {read}' runs under sandbox profile '{profile}'", "connector: 1 you may not read"]
    )


# -- what a profile costs --------------------------------------------------------------------------


async def test_a_first_start_and_a_call_under_a_named_profile_are_timed_beside_the_default(
    stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    maker, sharees = person_key(stack, uniq), [person_key(stack, uniq) for _ in range(_TIMED_STARTS)]
    profile = await create_sandbox_profile(stack.api(), uniq, shared_with=[maker.owner_id], idle_seconds=600)
    servers: dict[str, tuple[str, str]] = {}
    for named in (DEFAULT_SANDBOX_PROFILE, profile):
        connector, name = await _connected(stack, uniq, maker, named)
        shared = {"with": [sharee.owner_id for sharee in sharees]}
        await api_of(stack, maker).post(f"/api/connectors/{connector}/share", json=shared)
        servers[named] = (connector, name)
    starts: dict[str, list[float]] = {named: [] for named in servers}
    calls: dict[str, list[float]] = {named: [] for named in servers}

    # The two profiles take turns, so what else the host does weighs on both alike.
    for sharee in sharees:
        for named, (connector, _name) in servers.items():
            assert await sandbox_of(sharee.owner_id, named) is None
            _, milliseconds = await timed(start_connect(api_of(stack, sharee), connector, way="connect"))
            assert await sandbox_of(sharee.owner_id, named) is not None
            starts[named].append(milliseconds)
    for _ in range(_TIMED_CALLS):
        for named, (_connector, name) in servers.items():
            _, milliseconds = await timed(_host(stack, name, maker))
            calls[named].append(milliseconds)

    for act, taken in (("first_start", starts), ("call", calls)):
        for named, figures in taken.items():
            under = "default" if named == DEFAULT_SANDBOX_PROFILE else "named"
            record_property(f"{act}_under_{under}_profile_ms", round(statistics.median(figures), 1))
