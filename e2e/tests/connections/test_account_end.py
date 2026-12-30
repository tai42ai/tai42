"""An account's end: one choice over all it owns, read before it is made, by every door that ends one.

Over ``ownership_stack`` (access control on, a scheduling backend, people signing in):

- the principals door for an account no accounts provider claims, and the provider's own action for a member, over
  HTTP and by ``tai``: the reading names what the choice decides and what others use of it; kept, each thing is the
  administrator's; deleted, each is gone with the account;
- each thing others use is told with its holders, by name where the reader may read them and as one count per kind
  where not, before the end and in the administrator's notification of it;
- deleted, a schedule naming a thing that went is paused at once with the words of what is gone, and others'
  connections of a deleted connector end; kept, neither changes;
- a change of owner — a transfer, a keep, a disable by either door — empties every private credential the things
  carry: a connector's sign-in client, a hook's and a route's key, a secret variable's value;

over ``access_controlled_doors_stack``, which serves the backup's doors: a restore writes a moved connector as it was
stored, its new owner's, and reports a moved hook, which names no key, and skips it;

over ``sessions_stack``, whose sandbox serves one member's commands: a removal ends the account's command sandbox and
removes its disks, of an account that owns nothing else too, and a disable leaves them.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
from tai42_contract.accounts import OwnedChoice
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key

from tai42_e2e.connections import (
    UNSERVED_MCP_URL,
    connect_shared,
    connector_directory,
    create_connector,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.keys import mint_key_for, mint_owned, signed_in_member
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.manifests.feature_env import sandbox_fake_root
from tai42_e2e.member_admin import handle_for_user, remove_member_raw, resolve_row_action_key, update_member
from tai42_e2e.notifications_feed import end_told
from tai42_e2e.principals import (
    PRINCIPALS_PATH,
    create_principal,
    disable_principal,
    display_name_of,
    remove_principal,
)
from tai42_e2e.seeded_records import seed_sandbox_profile, seed_variable
from tai42_e2e.session_setup import template
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.tai_cli import cli_text, run_tai
from tai42_e2e.team_things import act_on_team_thing, team_things_page, team_things_rows
from tai42_e2e.tool_calls import wait_served
from tai42_e2e_fixtures.bind_refusal_names import BIND_REFUSAL_PROBE
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer
from tai42_e2e_fixtures.sandbox_disks import home_disk, workspace_disk
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR

from ._connector_reach_support import SCHEDULABLE, make_schedulable, schedule_branch

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:interactions",
    "kind:accounts",
    "kind:backend",
    "kind:connectors",
    "kind:versioning",
    "setting:extension:schedule_task",
    "setting:seeded-access-control",
    "probe-tools",
)

#: The door an account is ended through: the principals' own, or the action of the provider that claims the member.
Door = Literal["principals-door", "member-action"]

_DOORS = pytest.mark.parametrize("door", ["principals-door", "member-action"])
_CHOICES = pytest.mark.parametrize("owned", ["keep", "delete"])

#: The completer takes an owed tell within one interval; the wait allows two and the reads around them.
_TOLD_DEADLINE = 2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS + 15.0

#: A cadence no schedule fires on within a case.
_IDLE_CADENCE = {"kind": "interval", "every": 3600}


@dataclass(frozen=True)
class Account:
    """An account of the deployment: its principal, its display name, its client, and one key of its own."""

    principal: str
    name: str
    api: ApiClient
    key_id: str
    token: str


async def _member(stack: TaiStack, uniq: Callable[[str], str], *, role: str) -> Account:
    """A member the accounts provider claims, signed in."""
    root = stack.api()
    principal, api = await signed_in_member(stack, root, uniq, role=role)
    key_id, token = await mint_owned(api, uniq, scopes=["*"] if role == "admin" else None)
    return Account(principal, await display_name_of(root, principal), api, key_id, token)


async def _service(stack: TaiStack, uniq: Callable[[str], str]) -> Account:
    """An editor no accounts provider claims, acting through its key."""
    root = stack.api()
    principal, name = await create_principal(root, uniq, kind="service")
    key_id, token = await mint_key_for(root, uniq, principal)
    return Account(principal, name, root.with_token(token), key_id, token)


async def _ended_by(stack: TaiStack, uniq: Callable[[str], str], door: Door) -> Account:
    """An account ``door`` ends."""
    return await (_service(stack, uniq) if door == "principals-door" else _member(stack, uniq, role="admin"))


async def _remove(admin: Account, account: Account, door: Door, owned: OwnedChoice | None) -> None:
    if door == "principals-door":
        await remove_principal(admin.api, account.principal, owned=owned)
        return
    handle = await handle_for_user(admin.api, account.principal)
    removed = await remove_member_raw(admin.api, handle, owned=owned)
    assert removed.status_code == 200, removed.text


async def _reading(api: ApiClient, account: Account) -> dict[str, Any]:
    """What the end of ``account`` would do, as ``api``'s caller reads it."""
    return await api.get(f"{PRINCIPALS_PATH}/{account.principal}/end")


def _gone(account: Account) -> dict[str, str]:
    """The refusal of a door asked about ``account`` once it is removed."""
    return {"error": f"principal {account.principal} does not exist"}


def _slug(uniq: Callable[[str], str], prefix: str) -> str:
    return uniq(prefix).replace("_", "-")


async def _connector(api: ApiClient, name: str, **fields: Any) -> str:
    """A connector over an MCP server by its URL, ``api``'s caller's: its id."""
    return str((await create_connector(api, name, UNSERVED_MCP_URL, **fields))["id"])


async def _preset(api: ApiClient, name: str, *, base_tool: str = "e2e_echo", **fields: Any) -> str:
    body = {"name": name, "base_tool": base_tool, "description": "an echo", "fixed_kwargs": {}, **fields}
    await api.post("/api/presets", json=body)
    return name


async def _schedule(account: Account, name: str, target: dict[str, Any]) -> str:
    body = {"schedule_name": name, "cadence": _IDLE_CADENCE, "runs_as": account.key_id, **target}
    await account.api.post("/api/schedules", json=body)
    return name


async def _hook(account: Account, name: str, target: dict[str, Any]) -> str:
    await account.api.post("/api/hooks", json={"name": name, "topic": name, "runs_as": account.key_id, **target})
    return name


async def _route(account: Account, name: str, target: dict[str, Any]) -> str:
    body = {"door": "api:conversations-messages", "runs_as": account.key_id, **target}
    await account.api.post(f"/api/conversations/{name}", json=body)
    return name


def _tool(name: str, **tool_kwargs: Any) -> dict[str, Any]:
    return {"target_kind": "tool", "target_name": name, "tool_kwargs": tool_kwargs}


async def _shared_connection(member: Account) -> str:
    """The deployment's shared connection of the sign-in connector, ``member``'s."""
    return await connect_shared(member.api, SIGNIN_CONNECTOR, "form", {"token": "e2e-account-end-token"})


async def _one_of_every_team_kind(stack: TaiStack, uniq: Callable[[str], str], account: Account) -> dict[str, str]:
    """One record of each of the platform's team kinds, ``account``'s own: its name by its kind's many-form noun."""
    api = account.api
    file = f"{_slug(uniq, 'owned')}.txt"
    await api.post("/api/storage/resources", json={"id": file, "content_text": "owned"})
    link = _slug(uniq, "owned-link")
    await api.post(
        "/api/hooks/trigger-links",
        json={"name": link, "topic": link, "ttl_seconds": None, "runs_as": account.key_id},
    )
    profile, variable = _slug(uniq, "owned-profile"), uniq("owned").upper()
    seed_sandbox_profile(stack, profile, owner=account.principal, idle_seconds=600)
    seed_variable(stack, variable, "a value", owner=account.principal)
    recorded = _tool("e2e_record", key=link, value="fired")
    return {
        "agents": await template(api, uniq),
        "connectors": await _connector(api, uniq("owned")),
        "files": file,
        "hooks": await _hook(account, _slug(uniq, "owned-hook"), recorded),
        "presets": await _preset(api, _slug(uniq, "owned-preset")),
        "routes": await _route(
            account, _slug(uniq, "owned-route"), {"target_kind": "tool", "target_name": "e2e_door_context"}
        ),
        "sandbox profiles": profile,
        "schedules": await _schedule(account, _slug(uniq, "owned-schedule"), recorded),
        "trigger links": link,
        "variables": variable,
    }


#: The kinds that fire later, each a key's run.
_FIRE_LATER = ("hooks", "routes", "schedules", "trigger links")


# One record of every kind is made, read and moved or removed: the case carries its own bound.
@pytest.mark.timeout(300)
@_DOORS
@_CHOICES
async def test_a_removal_reads_what_the_account_owns_and_keeps_or_deletes_each(
    ownership_stack: TaiStack, uniq: Callable[[str], str], door: Door, owned: OwnedChoice
) -> None:
    stack = ownership_stack
    admin = await _member(stack, uniq, role="admin")
    account = await _ended_by(stack, uniq, door)
    things = await _one_of_every_team_kind(stack, uniq, account)
    used: list[dict[str, Any]] = []
    if door == "member-action":
        # Only a member shares a connection with everyone.
        connection = await _shared_connection(account)
        things = {"connections": connection, **things}
        noun = (await connector_directory(admin.api))[SIGNIN_CONNECTOR]["noun"]["one"]
        used = [
            {
                "kind": "connections",
                "noun": "connection",
                "name": connection,
                "summaries": [f"everyone without another {noun}, and whoever names it"],
            }
        ]

    reading = await _reading(admin.api, account)
    assert reading["owns"] == [
        {"kind": noun.replace(" ", "-"), "noun": noun, "names": [name]} for noun, name in things.items()
    ]
    assert _summarised(reading) == used

    await _remove(admin, account, door, owned)

    await admin.api.get(f"{PRINCIPALS_PATH}/{account.principal}/end", expect=404)
    assert await team_things_page(admin.api, owners=[account.principal], expect=404) == _gone(account)
    assert (await _reading(admin.api, admin))["owns"] == (reading["owns"] if owned == "keep" else [])
    message = await end_told(admin.api, account.name, "removed", deadline=_TOLD_DEADLINE)
    if owned == "keep":
        counts = ", ".join(f"1 {noun}" for noun in things)
        assert f"Passed to you: {counts} ({', '.join(things.values())})." in message, message
        needing = message.split("Need a key of yours to run as: ", 1)[1]
        for noun in _FIRE_LATER:
            assert things[noun] in needing, message
        if "connections" in things:
            await admin.api.delete(f"/api/connections/{things['connections']}")
    else:
        assert "Passed to you" not in message, message
        went = message.split("Removed with the account: ", 1)[1]
        for noun, name in things.items():
            assert f"1 {noun} ({name})" in went, message


def _summarised(reading: dict[str, Any]) -> list[dict[str, Any]]:
    """The things of ``reading`` others use, each with its holders' lines alone."""
    return [
        {
            "kind": thing["kind"],
            "noun": thing["noun"],
            "name": thing["name"],
            "summaries": [holder["summary"] for holder in thing["holders"]],
        }
        for thing in reading["used_by_others"]
    ]


@dataclass(frozen=True)
class Used:
    """What an account shares with another, and what of the other's names each thing.

    ``agent``, ``connector`` and ``preset`` are the account's, ``tool`` the connector's one the other's
    ``connection`` serves. The schedules ``on_preset``, ``on_tool`` and ``on_agent`` fire each; ``composer`` is the
    preset that composes the account's, and ``route`` the route at its agent.
    """

    account: Account
    other: Account
    agent: str
    connector: str
    display_name: str
    preset: str
    tool: str
    connection: str
    on_preset: str
    on_tool: str
    on_agent: str
    composer: str
    route: str


async def _used_by_another(
    stack: TaiStack, uniq: Callable[[str], str], admin: Account, served: ManagedHttpMcpServer
) -> Used:
    """An account's agent, connector and preset, each named by things of another's.

    The administrator may read the other's composing preset, route and two of the schedules; the other's hook and
    agent at the preset and the schedule at the agent are private to it."""
    await served.wait_serving()
    account, other = await _service(stack, uniq), await _service(stack, uniq)
    api = other.api
    sharing = {"with": [other.principal]}
    agent = await template(account.api, uniq)
    await account.api.post(f"/api/agents/{agent}/share", json=sharing)
    preset = await _preset(account.api, _slug(uniq, "used"), extensions=SCHEDULABLE)
    await account.api.post(f"/api/presets/{preset}/share", json=sharing)
    name = uniq("used")
    connector = await _connector(account.api, name, definition={"url": served.url}, **sharing)
    connection = str((await start_connect(api, connector, way="connect"))["connection_id"])
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=other.token, ports=(stack.port_a,))
    await make_schedulable(account.api, tool)
    await wait_served(stack, schedule_branch(tool), token=other.token, ports=(stack.port_a,))

    used = Used(
        account=account,
        other=other,
        agent=agent,
        connector=connector,
        display_name=f"Server {name}",
        preset=preset,
        tool=tool,
        connection=connection,
        on_preset=await _schedule(other, _slug(uniq, "on-preset"), _tool(preset, payload="fired")),
        on_tool=await _schedule(other, _slug(uniq, "on-tool"), _tool(tool)),
        on_agent=await _schedule(
            other,
            _slug(uniq, "on-agent"),
            {"target_kind": "agent", "target_name": agent, "input": {"text": "fired"}},
        ),
        composer=await _preset(
            api,
            _slug(uniq, "composer"),
            base_tool=BIND_REFUSAL_PROBE,
            fixed_kwargs={"tool": preset, "tool_kwargs": {}},
        ),
        route=await _route(other, _slug(uniq, "at-agent"), {"target_kind": "agent", "target_name": agent}),
    )
    await _hook(other, _slug(uniq, "on-preset"), _tool(preset, payload="fired"))
    await template(api, uniq, tools=[preset])
    read_by_admin = {"with": [admin.principal]}
    for resource in (
        f"/api/schedules/{used.on_preset}",
        f"/api/schedules/{used.on_tool}",
        f"/api/presets/{used.composer}",
        f"/api/conversations/{used.route}",
    ):
        await api.post(f"{resource}/share", json=read_by_admin)
    return used


@pytest.mark.timeout(300)
async def test_what_others_use_is_told_by_name_where_the_reader_may_read_it_and_counted_where_not(
    ownership_stack: TaiStack, uniq: Callable[[str], str], served: ManagedHttpMcpServer
) -> None:
    stack = ownership_stack
    admin = await _member(stack, uniq, role="admin")
    used = await _used_by_another(stack, uniq, admin, served)
    # The account's own things name each other, and are no use by others.
    await _schedule(used.account, _slug(uniq, "own"), _tool(used.preset, payload="fired"))

    reading = await _reading(admin.api, used.account)

    told = {(thing["noun"], thing["name"]): sorted(thing["summaries"]) for thing in _summarised(reading)}
    assert told == {
        ("agent", used.agent): sorted(
            [
                "schedule: 1 you may not read",
                f"conversation route '{used.route}' targets '{used.agent}'",
            ]
        ),
        ("connector", used.connector): sorted(
            ["1 connection of others", f"schedule '{used.on_tool}' fires '{used.tool}'"]
        ),
        ("preset", used.preset): sorted(
            [
                f"preset '{used.composer}' composes '{used.preset}'",
                f"schedule '{used.on_preset}' fires '{used.preset}'",
                "hook: 1 you may not read",
                "agent: 1 you may not read",
            ]
        ),
    }

    await _remove(admin, used.account, "principals-door", "delete")

    dependents = "; ".join(
        f"{thing['noun']} {thing['name']} ({', '.join(thing['summaries'])})" for thing in _summarised(reading)
    )
    message = await end_told(admin.api, used.account.name, "removed", deadline=_TOLD_DEADLINE)
    assert f"Used by others, whose uses fail from now on: {dependents}." in message, message


async def _paused_with(other: Account, schedule: str) -> tuple[bool, str | None]:
    """Whether ``schedule`` is paused, and the error its row holds."""
    (row,) = [row for row in await other.api.get("/api/schedules") if row["name"] == schedule]
    return row["paused"], row["error"] and row["error"]["message"]


@pytest.mark.timeout(300)
@_CHOICES
async def test_a_schedule_naming_a_thing_that_went_is_paused_and_others_connections_of_it_end(
    ownership_stack: TaiStack, uniq: Callable[[str], str], served: ManagedHttpMcpServer, owned: OwnedChoice
) -> None:
    stack = ownership_stack
    admin = await _member(stack, uniq, role="admin")
    used = await _used_by_another(stack, uniq, admin, served)

    await _remove(admin, used.account, "principals-door", owned)

    paused = {name: await _paused_with(used.other, name) for name in (used.on_agent, used.on_preset, used.on_tool)}
    connection = await used.other.api.get(f"/api/connections/{used.connection}")
    if owned == "keep":
        assert paused == dict.fromkeys(paused, (False, None))
        assert (connection["state"], connection["state_text"]) == ("connected", None), connection
        return
    # A backend that holds no paused schedule takes the error alone.
    holds = stack.infra.variants.backend.holds_paused_schedules
    assert paused == {
        used.on_agent: (holds, f"agent {used.agent} does not exist (deleted)"),
        used.on_preset: (holds, f"tool {used.preset} does not exist (deleted)"),
        used.on_tool: (holds, f"tool {used.tool} does not exist (deleted)"),
    }
    assert (connection["state"], connection["state_text"]) == (
        "revoked",
        f"{used.display_name} does not exist (deleted)",
    ), connection


def _stored_values(stack: TaiStack, *names: str) -> dict[str, tuple[bool, str | None, bool]]:
    """Each variable of ``names`` as stored: whether it is a secret, its plain value, and whether it holds a sealed
    one."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT name, secret, value, sealed_value IS NOT NULL FROM variables WHERE name = ANY(%s)", (list(names),)
        )
        return {name: (secret, value, sealed) for name, secret, value, sealed in cur.fetchall()}


@pytest.mark.parametrize("act", ["transfer", "keep", "disable-principals-door", "disable-member-action"])
async def test_a_change_of_owner_empties_every_private_credential_the_things_carry(
    ownership_stack: TaiStack, uniq: Callable[[str], str], server: OAuthMcpServer, act: str
) -> None:
    stack = ownership_stack
    admin = await _member(stack, uniq, role="admin")
    account = await _ended_by(stack, uniq, "member-action" if act == "disable-member-action" else "principals-door")
    client = {"client_id": "makers-app", "client_secret": "makers-secret"}
    connector = await _connector(
        account.api, uniq("moved"), definition={"url": server.mcp_url}, credential={"kind": "oauth", "client": client}
    )
    hook = await _hook(account, _slug(uniq, "moved-hook"), _tool("e2e_record", key="moved", value="fired"))
    route = await _route(
        account, _slug(uniq, "moved-route"), {"target_kind": "tool", "target_name": "e2e_door_context"}
    )
    secret, plain = uniq("secret").upper(), uniq("plain").upper()
    seed_variable(stack, secret, "a secret", owner=account.principal, secret=True)
    seed_variable(stack, plain, "a value", owner=account.principal)
    before = await account.api.get(f"/api/connectors/{connector}")
    assert (before["client_credentials"], before["credential"]["client"]["client_id"]) == ("set", "makers-app"), before
    assert _stored_values(stack, secret, plain) == {secret: (True, None, True), plain: (False, "a value", False)}

    if act == "transfer":
        for kind, name in (("connectors", connector), ("hooks", hook), ("routes", route), ("variables", secret)):
            await act_on_team_thing(admin.api, kind, name, "transfer")
        await act_on_team_thing(admin.api, "variables", plain, "transfer")
    elif act == "keep":
        await _remove(admin, account, "principals-door", "keep")
    elif act == "disable-principals-door":
        await disable_principal(admin.api, account.principal)
    else:
        await update_member(admin.api, await handle_for_user(admin.api, account.principal), disabled=True)

    after = await admin.api.get(f"/api/connectors/{connector}")
    assert after["source"]["owner"] == admin.principal, after
    assert (after["client_credentials"], after["credential"]["client"]) == ("not set", None), after
    moved_hook = (await listed_rows(admin.api, "/api/hooks"))[hook]
    assert (moved_hook["owner"], moved_hook["runs_as"]) == (admin.principal, None), moved_hook
    moved_route = await admin.api.get(f"/api/conversations/{route}")
    assert (moved_route["owner"], moved_route["runs_as"]) == (admin.principal, None), moved_route
    assert _stored_values(stack, secret, plain) == {secret: (True, None, False), plain: (False, "a value", False)}
    if act == "keep":
        assert await team_things_page(admin.api, owners=[account.principal], expect=404) == _gone(account)
    else:
        assert await team_things_rows(admin.api, owners=[account.principal], kind="variables") == []


@pytest.mark.needs("store:redis")
async def test_a_restore_writes_a_moved_connector_as_stored_and_skips_a_moved_hook(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    root = stack.api()
    admin = await _member(stack, uniq, role="admin")
    maker = await _service(stack, uniq)
    connector = await _connector(maker.api, uniq("moved"))
    hook = await _hook(maker, _slug(uniq, "moved-hook"), _tool("e2e_record", key="moved", value="fired"))
    await act_on_team_thing(admin.api, "connectors", connector, "transfer")
    await act_on_team_thing(admin.api, "hooks", hook, "transfer")
    sections = ["connectors", "webhooks"]
    exported = await root.request_raw("POST", "/api/backup/export", json={"sections": sections})
    assert exported.status_code == 200, exported.text
    moved = (await connector_directory(admin.api))[connector]
    await admin.api.delete(f"/api/connectors/{connector}")
    await admin.api.delete(f"/api/hooks/{hook}")

    restored = await root.post("/api/backup/import", json={"document": exported.json(), "sections": sections})

    assert restored["sections"]["connectors"]["created"] == 1, restored
    assert (await connector_directory(admin.api))[connector] == moved
    assert (moved["source"]["owner"], moved["source"]["runs_as"]) == (admin.principal, None), moved
    assert connector not in await connector_directory(maker.api)
    refused = f"hook '{hook}': a hook needs a key to run as: set runs_as"
    assert refused in restored["sections"]["webhooks"]["errors"], restored
    assert hook not in await listed_rows(admin.api, "/api/hooks")


def _disks_there(stack: TaiStack, account: Account) -> list[bool]:
    """Whether each of the two disks of ``account``'s command sandbox is there."""
    root, key = sandbox_fake_root(stack.resources), command_workspace_key(account.principal, DEFAULT_SANDBOX_PROFILE)
    return [os.path.isdir(disk) for disk in (workspace_disk(root, key), home_disk(root, key))]


async def _command_connector(api: ApiClient, name: str, **fields: Any) -> str:
    """A connector whose server the platform runs in the sandbox of whoever connects it: its id."""
    definition = {"command": sys.executable, "args": ["-m", "tai42_e2e_fixtures.managed_mcp_server"]}
    return await _connector(api, name, type="mcp-command", definition=definition, **fields)


@pytest.mark.needs("kind:sandbox")
async def test_a_removal_takes_the_command_sandbox_of_an_account_with_its_connector(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack, root = sessions_stack, sessions_stack.api()
    account = await _service(stack, uniq)
    connector = await _command_connector(account.api, uniq("command"))
    await start_connect(account.api, connector, way="connect")
    assert _disks_there(stack, account) == [True, True]

    await remove_principal(root, account.principal, owned="delete")

    assert _disks_there(stack, account) == [False, False]
    assert connector not in await connector_directory(root)


@pytest.mark.needs("kind:sandbox")
async def test_a_removal_takes_the_command_sandbox_of_an_account_owning_nothing_and_a_disable_leaves_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack, root = sessions_stack, sessions_stack.api()
    account = await _service(stack, uniq)
    connector = await _command_connector(root, uniq("command"), **{"with": [account.principal]})
    connection = (await start_connect(account.api, connector, way="connect"))["connection_id"]
    await account.api.delete(f"/api/connections/{connection}")
    assert await _reading(root, account) == {"owns": [], "used_by_others": []}

    await disable_principal(root, account.principal)
    assert _disks_there(stack, account) == [True, True]

    await remove_principal(root, account.principal)
    assert _disks_there(stack, account) == [False, False]


#: The line every reading of the command line ends with.
_GOES = "Their sessions end; their keys and private connections go; their command sandbox and its disks go."


async def _command_of(admin: Account, account: Account, door: Door, owned: OwnedChoice | None) -> list[str]:
    """The arguments of the command that ends ``account`` through ``door``, asking nothing."""
    if door == "principals-door":
        return ["principals", "delete", account.principal, *([] if owned is None else ["--owned", owned]), "--yes"]
    handle = await handle_for_user(admin.api, account.principal)
    key = await resolve_row_action_key(admin.api, handle, scope="member_row", destructive=True)
    given = json.dumps({} if owned is None else {"owned": owned})
    return [
        *("auth", "member-actions", "invoke", "--action-key", key),
        *("--target-handle", handle, "--input", given, "--yes"),
    ]


@pytest.mark.needs("cli")
@pytest.mark.parametrize(
    ("owned", "chosen"),
    [
        ("keep", "Keep them as mine"),
        ("delete", "Delete them — Everything that uses them fails from now on."),
    ],
)
@_DOORS
async def test_the_command_prints_the_reading_and_asks_for_the_choice(
    ownership_stack: TaiStack,
    uniq: Callable[[str], str],
    tmp_path: Path,
    door: Door,
    owned: OwnedChoice,
    chosen: str,
) -> None:
    stack = ownership_stack
    admin, other = await _member(stack, uniq, role="admin"), await _service(stack, uniq)
    account = await _ended_by(stack, uniq, door)
    agent = await template(account.api, uniq)
    preset = await _preset(account.api, _slug(uniq, "used"), extensions=SCHEDULABLE)
    await _preset(account.api, _slug(uniq, "unused"))
    await account.api.post(f"/api/presets/{preset}/share", json={"with": [other.principal]})
    await _schedule(other, _slug(uniq, "on-preset"), _tool(preset, payload="fired"))
    reading = [
        "Owns 1 agents",
        "Owns 2 presets",
        "Used by others:",
        f"preset {preset} — schedule: 1 you may not read",
    ]

    unchosen = run_tai(stack.origin(), admin.token, tmp_path, *await _command_of(admin, account, door, None))
    assert unchosen.returncode == 2, unchosen.stderr
    assert unchosen.stderr.splitlines()[: len(reading)] == reading, unchosen.stderr
    # The usage error is drawn in a box, its text wrapped to the box's width.
    refused = " ".join(re.sub(r"[│╭╮╰╯─]", " ", unchosen.stderr).split())
    assert f"{account.name} owns things: choose to keep or delete them" in refused, unchosen.stderr
    assert [row["name"] for row in await team_things_rows(admin.api, owners=[account.principal], kind="agents")] == [
        agent
    ]

    ended = run_tai(stack.origin(), admin.token, tmp_path, *await _command_of(admin, account, door, owned))
    cli_text(ended)
    assert ended.stderr.splitlines() == [*reading, chosen, _GOES], ended.stderr
    kept = {row["name"] for row in await admin.api.get("/api/presets")}
    assert (preset in kept) == (owned == "keep")


@pytest.mark.needs("cli")
async def test_the_command_asks_no_choice_over_an_account_owning_nothing(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = ownership_stack
    admin, account = await _member(stack, uniq, role="admin"), await _service(stack, uniq)

    ended = run_tai(stack.origin(), admin.token, tmp_path, *await _command_of(admin, account, "principals-door", None))

    cli_text(ended)
    assert ended.stderr.splitlines() == ["Owns nothing.", "Nothing of theirs is used by others.", _GOES], ended.stderr
    await admin.api.get(f"{PRINCIPALS_PATH}/{account.principal}/end", expect=404)
