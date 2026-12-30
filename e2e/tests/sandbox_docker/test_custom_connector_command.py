"""Custom connectors whose MCP server the platform runs by a command, each in a sandbox of its person's.

The stack runs the docker provider on the live engine with the published command image, its two replicas each
starting its own server processes. A case creates a connector through the public routes, connects as the people it
seeds, and reads where the server ran from the server's own answers and from the engine. The offer on a provider
that keeps nobody apart runs on a second stack, over the fixture provider, and what a deployment that names no
command image offers on a third.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_e2e.booting import boot_stack
from tai42_e2e.connections import (
    NO_CREDENTIAL,
    connect_shared,
    connector_directory,
    disconnect_all,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import provision_human
from tai42_e2e.manifests import KEYED_CONNECTOR
from tai42_e2e.principals import create_principal, disable_principal
from tai42_e2e.seeded_records import seed_sandbox_profile, seed_variable
from tai42_e2e.seeding import SeededKey, seed_editor_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.topology import Infra
from tai42_e2e_fixtures.connector_type import OWNER_SESSION_SOURCE, OWNER_SESSION_TYPE
from tai42_e2e_fixtures.fingerprint import fingerprint

from ._command_server import REFUSED_KEY
from ._command_support import (
    NO_COMMAND_IMAGE,
    NOT_ISOLATED,
    SHORT_IDLE_SECONDS,
    Move,
    api_of,
    ask,
    asleep,
    booted_docker_command_stack,
    call_refusal,
    command_body,
    host_command_stack,
    imageless_command_stack,
    kept,
    make_connector,
    sandbox_host,
    sandbox_of,
    served,
    stack_resources,
    transferred,
)
from ._support import PUBLIC_HOST

pytestmark = [
    pytest.mark.needs(
        "kind:connectors", "kind:identity", "mutable", "store", "topology:replicas", "process", "helper:docker-engine"
    ),
    pytest.mark.timeout(900),
]

_KEY_FIELD = {"kind": "form", "fields": [{"name": "E2E_ACCESS_KEY", "label": "Access key"}]}


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_command_stack(infra, tmp_path_factory.mktemp("command-docker"))


@pytest.fixture(scope="module")
def host_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    root = tmp_path_factory.mktemp("command-host")
    yield from boot_stack(infra, root, host_command_stack, resource_kwargs=stack_resources(), seed_auth=True)


@pytest.fixture(scope="module")
def imageless_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    root = tmp_path_factory.mktemp("command-imageless")
    yield from boot_stack(infra, root, imageless_command_stack, resource_kwargs=stack_resources(), seed_auth=True)


@pytest.fixture
def person(stack: TaiStack, uniq: Callable[[str], str]) -> Callable[[str], SeededKey]:
    """Seeds an editor, whose display name is their id."""

    def seed(name: str) -> SeededKey:
        owner = uniq(name)
        return seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")

    return seed


# -- helpers ---------------------------------------------------------------------------------------


def _owner_session_body(name: str, **definition: Any) -> dict[str, Any]:
    """A connector ``name`` whose program runs in its owner's sandbox, whoever calls it."""
    return {
        "name": name,
        "display_name": f"Server {name}",
        "type": OWNER_SESSION_TYPE,
        "definition": {"source": OWNER_SESSION_SOURCE, **definition},
        "credential": NO_CREDENTIAL,
    }


async def _refused_create(api: ApiClient, body: dict[str, Any]) -> tuple[int, str]:
    response = await api.request_raw("POST", "/api/connectors", json=body)
    return response.status_code, response.json()["error"]


async def _offer_refusals(api: ApiClient) -> set[str | None]:
    """Why each type that runs in a sandbox is not offered, ``None`` for one that is."""
    types = (await api.get("/api/connectors"))["types"]
    return {each["unavailable_reason"] for each in types if each["launch"] == "sandbox"}


async def _connect_key(api: ApiClient, connector: str, value: str) -> None:
    await start_connect(api, connector, way="credentials", fields={"e2e_access_key": value})


# -- where a server runs ---------------------------------------------------------------------------


async def test_each_person_s_server_runs_in_their_own_sandbox(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, sharee = person("maker"), person("sharee")
    types = {each["id"]: each for each in (await api_of(stack, maker).get("/api/connectors"))["types"]}
    assert [types[each]["unavailable_reason"] for each in ("mcp-command", OWNER_SESSION_TYPE)] == [None, None]

    name = uniq("cmd")
    body = command_body(name, credential=_KEY_FIELD, **{"with": [sharee.owner_id]})
    body["definition"]["env"] = {"E2E_REGION": "north"}
    connector = await make_connector(api_of(stack, maker), body)
    tool = f"{name}__where"
    ran = {}
    for key, value in ((maker, "maker-value"), (sharee, "sharee-value")):
        await _connect_key(api_of(stack, key), connector, value)
        await served(stack, tool, key.token)
        ran[key.owner_id] = where = await ask(stack, tool, key.token)
        assert where["env"] == {"E2E_ACCESS_KEY": fingerprint(value), "E2E_REGION": fingerprint("north")}
        assert (where["home"], where["cwd"]) == ("/home/sandbox", f"/workspace/mcp-command/{connector}")
        assert where["host"] == await sandbox_host(key.owner_id)
    assert ran[maker.owner_id]["host"] != ran[sharee.owner_id]["host"]


async def test_a_replica_keeps_one_process_per_connection(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, name = person("maker"), uniq("cmd")
    connector = await make_connector(api_of(stack, maker), command_body(name))
    await start_connect(api_of(stack, maker), connector, way="connect")
    tool = f"{name}__where"
    for port in (stack.port_a, stack.port_b):
        await served(stack, tool, maker.token, port=port)
    first = await ask(stack, tool, maker.token, replica_port=stack.port_a)
    again = await ask(stack, tool, maker.token, replica_port=stack.port_a)
    other = await ask(stack, tool, maker.token, replica_port=stack.port_b)
    assert again == first
    assert (other["host"], other["cwd"]) == (first["host"], first["cwd"])
    assert other["pid"] != first["pid"]


async def test_a_shared_connection_s_server_runs_in_its_sharer_s_sandbox(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    root, caller, name = stack.api(), person("caller"), uniq("cmd")
    sharer, session = await provision_human(stack, root, uniq, role="admin")
    api = root.with_token(session)
    connector = await make_connector(api, command_body(name, credential=_KEY_FIELD, **{"with": "*"}))
    await connect_shared(api, connector, "credentials", {"e2e_access_key": "sharer-value"})
    tool = f"{name}__where"
    await served(stack, tool, caller.token)
    where = await ask(stack, tool, caller.token)
    assert where["env"] == {"E2E_ACCESS_KEY": fingerprint("sharer-value")}
    assert where["host"] == await sandbox_host(sharer)
    assert await sandbox_of(caller.owner_id) is None


async def test_a_launcher_fetches_and_runs_a_published_server(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, name = person("maker"), uniq("cmd")
    definition = {"command": "uvx", "args": ["mcp-server-time==2026.10.28"]}
    connector = await make_connector(api_of(stack, maker), command_body(name, definition=definition))
    await start_connect(api_of(stack, maker), connector, way="connect")
    tool = f"{name}__get_current_time"
    await served(stack, tool, maker.token)
    assert (await ask(stack, tool, maker.token, timezone="UTC"))["timezone"] == "UTC"


# -- the sandbox profile ---------------------------------------------------------------------------


async def test_servers_under_one_profile_share_a_sandbox_made_with_its_limits(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, profile = person("maker"), uniq("profile")
    seed_sandbox_profile(stack, profile, owner=maker.owner_id, idle_seconds=600, cpu=0.5, memory_mb=256)
    one, sibling, apart = uniq("one"), uniq("sibling"), uniq("apart")
    for name, named in ((one, profile), (sibling, profile), (apart, None)):
        connector = await make_connector(api_of(stack, maker), command_body(name, sandbox_profile=named))
        await start_connect(api_of(stack, maker), connector, way="connect")
        await served(stack, f"{name}__where", maker.token)

    hosts = {name: (await ask(stack, f"{name}__where", maker.token))["host"] for name in (one, sibling, apart)}
    assert hosts[one] == hosts[sibling] != hosts[apart]
    for path in ("~/kept.txt", "/workspace/kept.txt"):
        await ask(stack, f"{one}__write", maker.token, path=path, text="kept")
        assert await ask(stack, f"{sibling}__read", maker.token, path=path) == {"text": "kept"}
        assert await ask(stack, f"{apart}__read", maker.token, path=path) == {"text": None}

    container = await sandbox_of(maker.owner_id, profile)
    assert container is not None
    limits = container["HostConfig"]
    assert (limits["NanoCpus"], limits["Memory"]) == (500_000_000, 256 * 1024 * 1024)


async def test_a_profile_s_network_stands_within_its_person_s_reach(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    root, maker, narrowed = stack.api(), person("maker"), person("narrowed")
    await root.put(f"/api/limits/{narrowed.owner_id}", json={"network_reach": "tools-only"})
    names: dict[str, str] = {}
    for network in ("none", "egress"):
        profile = uniq(f"profile-{network}")
        seed_sandbox_profile(stack, profile, owner=maker.owner_id, idle_seconds=600, network=network)
        names[network] = profile
    dials: dict[str, str] = {}
    for asked, profile in (("none", names["none"]), ("egress", names["egress"]), ("null", None)):
        name = uniq(f"cmd-{asked}").replace("-", "_")
        body = command_body(name, sandbox_profile=profile, **{"with": [narrowed.owner_id]})
        connector = await make_connector(api_of(stack, maker), body)
        for key in (maker, narrowed):
            await start_connect(api_of(stack, key), connector, way="connect")
            await served(stack, f"{name}__dial", key.token)
        dials[asked] = f"{name}__dial"

    peer = {"host": PUBLIC_HOST.host, "port": PUBLIC_HOST.port}
    reached = {asked: await ask(stack, tool, maker.token, **peer) for asked, tool in dials.items()}
    assert reached == {"none": {"opened": False}, "egress": {"opened": True}, "null": {"opened": True}}
    # A profile that names no network opens the most the caller's own reach allows.
    assert await ask(stack, dials["null"], narrowed.token, **peer) == {"opened": False}
    refusal = await call_refusal(stack, dials["egress"], narrowed.token, **peer)
    display_name = f"Server {dials['egress'].removesuffix('__dial')}"
    assert (
        f"{narrowed.owner_id}'s network reach is platform tools only; "
        f"connector {display_name} asks for network egress" in refusal
    )


async def test_an_idle_sandbox_sleeps_and_the_next_call_wakes_it_with_its_disks(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, profile, name = person("maker"), uniq("profile"), uniq("cmd")
    seed_sandbox_profile(stack, profile, owner=maker.owner_id, idle_seconds=SHORT_IDLE_SECONDS)
    connector = await make_connector(api_of(stack, maker), command_body(name, sandbox_profile=profile))
    await start_connect(api_of(stack, maker), connector, way="connect")
    await served(stack, f"{name}__where", maker.token)
    before = await ask(stack, f"{name}__where", maker.token)
    paths = ("~/kept.txt", "/workspace/kept.txt")
    for path in paths:
        await ask(stack, f"{name}__write", maker.token, path=path, text="kept")

    await asleep(maker.owner_id, profile)
    assert (await ask(stack, f"{name}__where", maker.token))["host"] != before["host"]
    for path in paths:
        assert await ask(stack, f"{name}__read", maker.token, path=path) == {"text": "kept"}

    # The profile is read where the sandbox is woken.
    await asleep(maker.owner_id, profile)
    await act_on_team_thing(stack.api(), "sandbox-profiles", profile, "disable")
    assert f"sandbox profile {profile} is disabled" in await call_refusal(stack, f"{name}__where", maker.token)
    await act_on_team_thing(stack.api(), "sandbox-profiles", profile, "enable")
    await ask(stack, f"{name}__where", maker.token)


# -- a server in its owner's sandbox ---------------------------------------------------------------


async def test_an_owner_session_server_is_given_its_owner_s_things_whoever_calls(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    owner, sharee, name = person("owner"), person("sharee"), uniq("own")
    for key in (owner, sharee):
        fields = {"e2e_api_key": f"{key.owner_id}-value"}
        await start_connect(api_of(stack, key), KEYED_CONNECTOR, way="key", fields=fields)
    secret, plain = uniq("secret").upper(), uniq("plain").upper()
    seed_variable(stack, secret, "secret-value", owner=owner.owner_id, secret=True)
    seed_variable(stack, plain, "plain-value", owner=owner.owner_id)
    body = _owner_session_body(name, connectors=[KEYED_CONNECTOR], variables=[secret, plain])
    connector = await make_connector(api_of(stack, owner), {**body, "with": [sharee.owner_id]})

    given = {
        "connections": {KEYED_CONNECTOR: {"e2e_api_key": fingerprint(f"{owner.owner_id}-value")}},
        "variables": {secret: fingerprint("secret-value"), plain: fingerprint("plain-value")},
    }
    for key in (owner, sharee):
        await start_connect(api_of(stack, key), connector, way="connect")
        await served(stack, f"{name}__given", key.token)
        assert await ask(stack, f"{name}__given", key.token) == given
    assert await sandbox_of(owner.owner_id) is not None
    assert await sandbox_of(sharee.owner_id) is None

    # The sharee's own connection serves nothing here: the server is given its owner's alone.
    await disconnect_all(api_of(stack, owner), KEYED_CONNECTOR, owner.owner_id)
    unserved = f"Server {name} cannot use {KEYED_CONNECTOR}: {owner.owner_id} has no usable connection for it"
    for key in (owner, sharee):
        assert unserved in await call_refusal(stack, f"{name}__given", key.token)


@pytest.mark.parametrize("move", [transferred, kept], ids=["transfer", "keep"])
async def test_a_moved_server_runs_in_its_new_owner_s_sandbox_without_the_moved_secret(
    stack: TaiStack,
    person: Callable[[str], SeededKey],
    uniq: Callable[[str], str],
    move: Move,
) -> None:
    former = person("former")
    secret, plain = uniq("secret").upper(), uniq("plain").upper()
    seed_variable(stack, secret, "secret-value", owner=former.owner_id, secret=True)
    seed_variable(stack, plain, "plain-value", owner=former.owner_id)
    reads: dict[str, tuple[str, str]] = {}
    for variable in (secret, plain):
        name = uniq("own")
        body = _owner_session_body(name, variables=[variable])
        reads[variable] = (name, await make_connector(api_of(stack, former), body))
    things = [("variables", secret), ("variables", plain)]
    things += [("connectors", connector) for _, connector in reads.values()]

    owner = await move(stack, former, things, person("receiver"))
    assert await sandbox_of(owner.owner_id) is None
    for name, connector in reads.values():
        await served(stack, f"{name}__given", owner.token)
        unconnected = await call_refusal(stack, f"{name}__given", owner.token)
        assert f"you have no connection for Server {name}: connect it" in unconnected
        await start_connect(api_of(stack, owner), connector, way="connect")

    emptied, standing = reads[secret][0], reads[plain][0]
    refusal = await call_refusal(stack, f"{emptied}__given", owner.token)
    assert f"Server {emptied} cannot read {secret}: has no value" in refusal
    assert await sandbox_of(owner.owner_id) is None
    given = await ask(stack, f"{standing}__given", owner.token)
    assert given == {"connections": {}, "variables": {plain: fingerprint("plain-value")}}
    assert await sandbox_of(owner.owner_id) is not None


# -- a start that fails ----------------------------------------------------------------------------


async def test_a_server_that_does_not_start_fails_its_own_caller_alone(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, sharee, name = person("maker"), person("sharee"), uniq("cmd")
    body = command_body(name, credential=_KEY_FIELD, **{"with": [sharee.owner_id]})
    connector = await make_connector(api_of(stack, maker), body)
    tool = f"{name}__where"
    for key, value in ((maker, "maker-value"), (sharee, REFUSED_KEY)):
        await _connect_key(api_of(stack, key), connector, value)
        await served(stack, tool, key.token)
    failed = await call_refusal(stack, tool, sharee.token)
    assert json.loads(failed[failed.index("{") :])["code"] == "upstream_mcp_unavailable"
    assert (await ask(stack, tool, maker.token))["env"] == {"E2E_ACCESS_KEY": fingerprint("maker-value")}


async def test_a_program_that_does_not_start_is_not_created(
    stack: TaiStack, person: Callable[[str], SeededKey], uniq: Callable[[str], str]
) -> None:
    maker, name = person("maker"), uniq("own")
    status, error = await _refused_create(
        api_of(stack, maker), _owner_session_body(name, source="raise SystemExit('no server here')")
    )
    assert status == 400, error
    assert error.startswith(f"Server {name} did not start: "), error
    assert name not in {view["name"] for view in (await connector_directory(api_of(stack, maker))).values()}


# -- a deployment that offers no command server ----------------------------------------------------


async def test_a_deployment_naming_no_command_image_offers_no_command_server(
    imageless_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = imageless_stack.api()
    assert await _offer_refusals(root) == {NO_COMMAND_IMAGE}
    for body in (command_body(uniq("cmd")), _owner_session_body(uniq("own"))):
        assert await _refused_create(root, body) == (400, NO_COMMAND_IMAGE)


# -- a provider that keeps nobody apart ------------------------------------------------------------


async def test_a_provider_that_does_not_isolate_serves_one_member_alone(
    host_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, token, name = host_stack.api(), str(host_stack.auth_token), uniq("cmd")

    assert await _offer_refusals(root) == {None}
    connector = await make_connector(root, command_body(name))
    await start_connect(root, connector, way="connect")
    tool = f"{name}__where"
    for port in (host_stack.port_a, host_stack.port_b):
        await served(host_stack, tool, token, port=port)
    assert (await ask(host_stack, tool, token, replica_port=host_stack.port_a))["env"] == {}

    second, _ = await create_principal(root, uniq, kind="human")
    assert await _offer_refusals(root) == {NOT_ISOLATED}
    assert await _refused_create(root, command_body(uniq("cmd"))) == (400, NOT_ISOLATED)
    # The other replica runs no process for the connection yet, so its call starts one.
    assert NOT_ISOLATED in await call_refusal(host_stack, tool, token, replica_port=host_stack.port_b)

    await disable_principal(root, second)
    assert await _offer_refusals(root) == {None}
    await ask(host_stack, tool, token, replica_port=host_stack.port_b)
