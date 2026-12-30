"""The ownership set's principals and its table of owned kinds.

A principal here is an account holding a seeded key — an editor, or an administrator for a kind only
administrators make: the key acts as its principal, and the set reads every act's owner against the
account, never the key. Where an accounts provider serves logins, a principal is signed in instead: its
account session and a key it mints. Each owned kind is driven through its own family's routes — its
create, its list (the caller's reach), its share and unshare — from one table, so every case runs on
every kind the same way. Named ``_ownership_support`` so its basename never collides with another suite's helper
module under prepend import mode.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlencode

from tai42_e2e import wait_for_async
from tai42_e2e.accounts_flow import invite_accept_login
from tai42_e2e.connections import UNSERVED_MCP_URL, connector_body, connector_directory, start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.jq_library import JQ_LIBRARY_FILES_PATH, jq_library_files, own_jq_library
from tai42_e2e.keys import mint_key_for, mint_owned
from tai42_e2e.manifests import OWNERSHIP_MEMBERS
from tai42_e2e.principals import create_principal
from tai42_e2e.sandbox_profiles import SANDBOX_PROFILES_PATH, sandbox_profile_path
from tai42_e2e.seeding import SeededKey, seed_another_key, seed_editor_principal, seed_owner_and_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text
from tai42_e2e_kinds.names import FAKE_KIND, SIGNIN_CONNECTOR

# A cadence far enough out that a schedule the table creates never fires during a case.
_IDLE_INTERVAL_SECONDS = 3600

#: A whole-second cadence a schedule fires on within a case — a scheduler re-arms on integer seconds.
FIRING_INTERVAL_SECONDS = 2
FIRING_CADENCE = {"kind": "interval", "every": FIRING_INTERVAL_SECONDS}

# The password every person the set signs in sets at its invite and signs in with again.
_PERSON_PASSWORD = "ownership-person-password-1"


#: The role a principal of the set holds.
Role = Literal["admin", "editor"]


def seed_principal(stack: TaiStack, uniq: Callable[[str], str], *, role: Role = "editor") -> SeededKey:
    """Seed a ``role`` account and its first key."""
    owner_id, key_id = slug(uniq, "owner"), slug(uniq, "owner-key")
    if role == "editor":
        return seed_editor_principal(stack.infra, stack.resources, owner_id=owner_id, key_id=key_id)
    token = seed_owner_and_key(stack.infra, stack.resources, owner_id=owner_id, key_id=key_id, scopes=["*"])
    return SeededKey(owner_id=owner_id, key_id=key_id, token=token)


def seed_second_key(stack: TaiStack, principal: SeededKey, uniq: Callable[[str], str]) -> SeededKey:
    """Seed another key of ``principal``'s account."""
    return seed_another_key(stack.infra, stack.resources, principal, key_id=slug(uniq, "second-key"))


def as_key(stack: TaiStack, key: SeededKey) -> ApiClient:
    """A client of ``stack`` authenticated as ``key``."""
    return key.api(stack.base_url())


def slug(uniq: Callable[[str], str], prefix: str) -> str:
    """A unique name usable where a route, topic, key or principal id is: no ``_``."""
    return uniq(prefix).replace("_", "-")


@dataclass(frozen=True)
class SignedInPerson:
    """A signed-in principal: its account session, the email it signs in with, and one key of its own."""

    principal: str
    email: str
    account: ApiClient
    key_id: str
    key: ApiClient
    token: str


async def sign_in_person(stack: TaiStack, uniq: Callable[[str], str], *, role: str) -> SignedInPerson:
    """Invite a ``role`` principal through the accounts provider, sign it in, and mint it a key of its own.

    An administrator's ``*`` key is an administrator's key; a member's is a restricted key."""
    root = stack.api(port=stack.port_a)
    email = f"{uniq('human')}@e2e.test"
    public = ApiClient(stack.origin(stack.port_a))
    principal, session = await invite_accept_login(root, public, email=email, role=role, password=_PERSON_PASSWORD)
    account = root.with_token(session)
    key_id, raw = await mint_owned(account, uniq, scopes=["*"] if role == "admin" else None)
    return SignedInPerson(
        principal=principal, email=email, account=account, key_id=key_id, key=root.with_token(raw), token=raw
    )


async def signed_in_again(stack: TaiStack, person: SignedInPerson) -> ApiClient:
    """A new account session of ``person``, whose sessions a disable deleted."""
    public = ApiClient(stack.origin(stack.port_a))
    login = await public.post("/api/login/password", json={"email": person.email, "password": _PERSON_PASSWORD})
    return stack.api(port=stack.port_a).with_token(login["token"])


async def form_connection(api: ApiClient, token: str) -> str:
    """A ``form`` connection of the sign-in connector made by ``api``'s principal: its id."""
    return str((await start_connect(api, SIGNIN_CONNECTOR, way="form", fields={"token": token}))["connection_id"])


@dataclass(frozen=True)
class KeyedPrincipal:
    """A principal no accounts provider claims, created through the principals door, and a key of its own."""

    principal: str
    name: str
    key: ApiClient


async def keyed_principal(
    stack: TaiStack, uniq: Callable[[str], str], *, kind: str = "human", role: str = "editor"
) -> KeyedPrincipal:
    """A ``kind`` principal holding ``role`` and a key minted for it; an administrator's key carries ``*``."""
    root = stack.api()
    principal, name = await create_principal(root, uniq, kind=kind, role=role)
    scopes = ["*"] if role == "admin" else None
    key = root.with_token((await mint_key_for(root, uniq, principal, scopes=scopes))[1])
    return KeyedPrincipal(principal=principal, name=name, key=key)


async def notifications_with_message(reader: ApiClient, message: str) -> list[dict[str, Any]]:
    """The records of ``reader``'s notifications feed whose message is ``message``."""
    listing = (await reader.get("/api/notifications"))["notifications"]
    return [record for record in listing if record["message"] == message]


@dataclass(frozen=True)
class OwnedKindDoors:
    """One owned kind as its routes serve it.

    ``kind_key`` is the key the kind is registered under, the one the administrator's door names it by;
    ``create`` writes the record ``name`` (naming ``runs_as`` where given, and the extra body
    fields given), answering the reply of the status ``expect`` names; ``listed`` answers the rows
    of the caller's reach by name, each the row its list serves;
    ``resource`` is the path of the record's own family, under which its ``/share`` and
    ``/unshare`` acts sit. ``key_field`` is the field of the create's reply holding the name the record is
    kept under, where the platform gives it one; ``lawful_name`` the form of a given name the kind's law
    admits; ``ownership_field`` the field of a share's reply holding the record's sharing, where the reply is
    more than that. ``maker_role`` is the role whose holders the kind's create serves.
    """

    kind_key: str
    noun: str
    fires_later: bool
    create: Callable[[ApiClient, str, str | None, dict[str, Any], int], Awaitable[Any]]
    listed: Callable[[ApiClient], Awaitable[dict[str, dict[str, Any]]]]
    resource: Callable[[str], str]
    key_field: str | None = None
    lawful_name: Callable[[str], str] = str
    ownership_field: str | None = None
    maker_role: Role = "editor"

    async def make(self, api: ApiClient, name: str, *, runs_as: str | None = None) -> str:
        """Create a record of ``name``; the name it is kept under, which every other act takes."""
        given = self.lawful_name(name)
        reply = await self.create(api, given, runs_as, {}, 200)
        return given if self.key_field is None else str(reply[self.key_field])

    async def share(self, api: ApiClient, name: str, share_with: list[str] | str, *, expect: int = 200) -> Any:
        """The owner's share act on ``name``: the record's sharing after it, or the refusal."""
        reply = await api.post(f"{self.resource(name)}/share", json={"with": share_with}, expect=expect)
        return self._sharing(reply, expect)

    async def unshare(self, api: ApiClient, name: str, *, expect: int = 200) -> Any:
        """The owner's unshare act on ``name``: the record's sharing after it, or the refusal."""
        return self._sharing(await api.post(f"{self.resource(name)}/unshare", expect=expect), expect)

    def _sharing(self, reply: Any, status: int) -> Any:
        return reply if self.ownership_field is None or status != 200 else reply[self.ownership_field]


def _with_runs_as(body: dict[str, Any], runs_as: str | None, extra: dict[str, Any]) -> dict[str, Any]:
    return {**body, **({} if runs_as is None else {"runs_as": runs_as}), **extra}


async def _create_schedule(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {
        "target_kind": "tool",
        "target_name": "e2e_record",
        "tool_kwargs": {"key": name, "value": "fired"},
        "cadence": {"kind": "interval", "every": _IDLE_INTERVAL_SECONDS},
        "schedule_name": name,
    }
    return await api.post("/api/schedules", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_schedules(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in await api.get("/api/schedules")}


async def _create_hook(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {
        "name": name,
        "topic": name,
        "target_kind": "tool",
        "target_name": "e2e_record",
        "tool_kwargs": {"key": name, "value": "fired"},
    }
    return await api.post("/api/hooks", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _create_trigger_link(
    api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int
) -> Any:
    body = {"name": name, "topic": name, "ttl_seconds": None}
    return await api.post("/api/hooks/trigger-links", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _create_route(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {"door": "api:conversations-messages", "target_kind": "tool", "target_name": "e2e_door_context"}
    return await api.post(f"/api/conversations/{name}", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _create_preset(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {"name": name, "base_tool": "e2e_echo", "description": "owned echo", "fixed_kwargs": {"payload": name}}
    return await api.post("/api/presets", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_presets(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in await api.get("/api/presets")}


async def _create_file(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {"id": name, "content_text": f"owned file {name}"}
    return await api.post("/api/storage/resources", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_files(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in (await api.get("/api/storage/resources"))["resources"]}


def connector_name(name: str) -> str:
    """``name`` as a connector may be named: no ``-``."""
    return name.replace("-", "_")


async def _create_connector(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = connector_body(connector_name(name), UNSERVED_MCP_URL, display_name=name)
    status = 201 if expect == 200 else expect
    return await api.post("/api/connectors", json=_with_runs_as(body, runs_as, extra), expect=status)


async def _listed_connectors(api: ApiClient) -> dict[str, dict[str, Any]]:
    directory = await connector_directory(api)
    return {key: view["source"] for key, view in directory.items() if "owner" in view["source"]}


def variable_name(name: str) -> str:
    """``name`` as a variable may be named: upper-case, no ``-``."""
    return name.upper().replace("-", "_")


async def _create_variable(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {"name": name, "value": f"owned variable {name}", "secret": False}
    return await api.post("/api/variables", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _create_sandbox_profile(
    api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int
) -> Any:
    status = 201 if expect == 200 else expect
    body = _with_runs_as({"name": name, "idle_seconds": 600}, runs_as, extra)
    return await api.post(SANDBOX_PROFILES_PATH, json=body, expect=status)


async def _create_state(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    declaration = {
        "description": f"owned state {name}",
        "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
        "subject_kinds": ["thread"],
        "default_subject_kind": "thread",
    }
    body = _with_runs_as({"declaration": declaration}, runs_as, extra)
    return await api.put(f"/api/states/{name}", json=body, expect=expect)


async def _create_state_template(
    api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int
) -> Any:
    document = {
        "kind": "state-template",
        "name": name,
        "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
    }
    body = _with_runs_as({"document": document}, runs_as, extra)
    return await api.put(f"/api/state-templates/{name}", json=body, expect=expect)


async def _listed_by_name(api: ApiClient, path: str) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in await api.get(path)}


def jq_library_key(name: str) -> str:
    """``name`` as a jq library file may be keyed: a path ending in ``.jq``."""
    return f"owned/{name}.jq"


async def _create_jq_library_file(
    api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int
) -> Any:
    # A def name is one over the whole library, so each file's one def is named after its key.
    text = f"def {re.sub(r'[^A-Za-z0-9]', '_', name)}: .;\n"
    files = {**await own_jq_library(api), name: text}
    return await api.put(JQ_LIBRARY_FILES_PATH, json=_with_runs_as({"files": files}, runs_as, extra), expect=expect)


async def _own_sharing(api: ApiClient, kind: str) -> dict[str, list[str] | str | None]:
    """Whom each ``kind`` record the caller owns is shared with, by name, as My things tells it."""
    sharing: dict[str, list[str] | str | None] = {}
    after: dict[str, str] = {}
    while True:
        page = await api.get(f"/api/ownership/my-things?{urlencode({'kind': kind, **after})}")
        sharing |= {row["name"]: row["shared_with"] for row in page["items"]}
        if page["next"] is None:
            return sharing
        after = {"after_kind": page["next"]["kind"], "after_name": page["next"]["name"]}


async def _listed_jq_library_files(api: ApiClient) -> dict[str, dict[str, Any]]:
    """The files in the caller's reach; the caller's own with whom each is shared, which their list does not serve."""
    rows = await jq_library_files(api)
    for key, shared_with in (await _own_sharing(api, "jq-library-files")).items():
        rows[key] |= {"visibility": "private" if shared_with is None else "shared", "shared_with": shared_with}
    return rows


SCHEDULES = OwnedKindDoors(
    "schedules", "schedule", True, _create_schedule, _listed_schedules, lambda n: f"/api/schedules/{n}"
)
HOOKS = OwnedKindDoors(
    "hooks", "hook", True, _create_hook, lambda api: listed_rows(api, "/api/hooks"), lambda n: f"/api/hooks/{n}"
)
TRIGGER_LINKS = OwnedKindDoors(
    "trigger-links",
    "trigger link",
    True,
    _create_trigger_link,
    lambda api: listed_rows(api, "/api/hooks/trigger-links"),
    lambda n: f"/api/hooks/trigger-links/{n}",
)
ROUTES = OwnedKindDoors(
    "routes",
    "route",
    True,
    _create_route,
    lambda api: listed_rows(api, "/api/conversations", key="route_name"),
    lambda n: f"/api/conversations/{n}",
)
PRESETS = OwnedKindDoors("presets", "preset", False, _create_preset, _listed_presets, lambda n: f"/api/presets/{n}")
FILES = OwnedKindDoors("files", "file", False, _create_file, _listed_files, lambda n: f"/api/storage/resources/{n}")
CONNECTORS = OwnedKindDoors(
    "connectors",
    "connector",
    False,
    _create_connector,
    _listed_connectors,
    lambda n: f"/api/connectors/{n}",
    key_field="id",
    ownership_field="source",
)
VARIABLES = OwnedKindDoors(
    "variables",
    "variable",
    False,
    _create_variable,
    lambda api: listed_rows(api, "/api/variables"),
    lambda n: f"/api/variables/{n}",
    lawful_name=variable_name,
)
SANDBOX_PROFILES = OwnedKindDoors(
    "sandbox-profiles",
    "sandbox profile",
    False,
    _create_sandbox_profile,
    lambda api: listed_rows(api, SANDBOX_PROFILES_PATH),
    sandbox_profile_path,
    maker_role="admin",
)
STATES = OwnedKindDoors(
    "states",
    "state",
    False,
    _create_state,
    lambda api: _listed_by_name(api, "/api/states"),
    lambda n: f"/api/states/{n}",
)
STATE_TEMPLATES = OwnedKindDoors(
    "state-templates",
    "state template",
    False,
    _create_state_template,
    lambda api: _listed_by_name(api, "/api/state-templates"),
    lambda n: f"/api/state-templates/{n}",
)
JQ_LIBRARY_FILES = OwnedKindDoors(
    "jq-library-files",
    "jq library file",
    False,
    _create_jq_library_file,
    _listed_jq_library_files,
    lambda n: f"{JQ_LIBRARY_FILES_PATH}/{n}",
    lawful_name=jq_library_key,
)

#: Every core owned kind the set drives, by the id its parametrized cases carry.
OWNED_KINDS = {
    "schedule": SCHEDULES,
    "hook": HOOKS,
    "trigger-link": TRIGGER_LINKS,
    "route": ROUTES,
    "preset": PRESETS,
    "file": FILES,
    "connector": CONNECTORS,
    "variable": VARIABLES,
    "sandbox-profile": SANDBOX_PROFILES,
    "state": STATES,
    "state-template": STATE_TEMPLATES,
    "jq-library-file": JQ_LIBRARY_FILES,
}

_KINDS_BY_KEY = {kind.kind_key: kind for kind in OWNED_KINDS.values()}

#: The four kinds that fire later, each naming the key it runs as.
FIRE_LATER_KINDS = {kind_id: kind for kind_id, kind in OWNED_KINDS.items() if kind.fires_later}


async def create_owned(
    stack: TaiStack,
    kind: OwnedKindDoors,
    maker: SeededKey,
    name: str,
    *,
    extra: dict[str, Any] | None = None,
    expect: int = 200,
) -> Any:
    """Create ``kind``'s record ``name`` as ``maker``'s key, running as that key where the kind fires later."""
    runs_as = maker.key_id if kind.fires_later else None
    return await kind.create(as_key(stack, maker), kind.lawful_name(name), runs_as, extra or {}, expect)


async def make_owned(stack: TaiStack, kind: OwnedKindDoors, maker: SeededKey, name: str) -> str:
    """Create ``kind``'s record of ``name`` as :func:`create_owned` does; the name it is kept under."""
    return await kind.make(as_key(stack, maker), name, runs_as=maker.key_id if kind.fires_later else None)


#: The reserved job kwarg a schedule's ``runs_as`` key rides on.
SCHEDULE_RUNS_AS_ARG = "backend_schedule_runs_as"


async def schedule_detail(stack: TaiStack, name: str, *, auth: str | None = None) -> dict[str, Any]:
    """The schedule ``name`` as ``backend_get_schedule`` answers it, job kwargs included, read with the key ``auth``."""
    return await mcp_answer(stack, auth, "backend_get_schedule", {"name": name})


def schedule_states(row: dict[str, Any]) -> tuple[bool, bool]:
    """A schedule row's own ``paused`` and its ownership ``enabled``."""
    return row["paused"], row["enabled"]


async def fires_beyond(stack: TaiStack, name: str, seen: int) -> int | None:
    """The count of the fires of the schedule ``name`` records, once it passes ``seen``."""
    count = len(stack.records(name))
    return count if count > seen else None


async def mcp_answer(stack: TaiStack, token: str | None, tool: str, arguments: dict[str, Any]) -> Any:
    """The answer of ``tool`` called over MCP as ``token``, which must not be a refusal.

    A tool is called over MCP, not the run-tool route, which is fenced to administrators."""
    return answer_of(await call_as(stack, token, tool, arguments))


async def mcp_refusal(stack: TaiStack, token: str | None, tool: str, arguments: dict[str, Any]) -> str:
    """The text of the refusal ``tool`` called over MCP as ``token`` answers."""
    return refusal_text(await call_as(stack, token, tool, arguments))


#: The fixture plugin's team-thing kind and its personal kind, by the key each is registered under.
BOARD_KIND_KEY = "e2e-boards"
NOTEBOOK_KIND_KEY = "e2e-notebooks"

#: The template's kind key: a team thing the agents family serves.
TEMPLATE_KIND_KEY = "agents"

#: Every registered team-thing kind the set drives, by its key: the table's, the template and the plugin's board.
TEAM_THING_KEYS = [*_KINDS_BY_KEY, TEMPLATE_KIND_KEY, BOARD_KIND_KEY]


def seed_team_thing_maker(stack: TaiStack, uniq: Callable[[str], str], kind_key: str) -> SeededKey:
    """Seed an account that may create a record of the team-thing kind ``kind_key``, and its first key."""
    kind = _KINDS_BY_KEY.get(kind_key)
    return seed_principal(stack, uniq, role="editor" if kind is None else kind.maker_role)


async def create_plugin_record(stack: TaiStack, token: str | None, noun: str, name: str) -> dict[str, Any]:
    """Create the fixture plugin's ``noun`` (a ``board`` or a ``notebook``) ``name`` as ``token``."""
    return await mcp_answer(stack, token, f"e2e_{noun}_create", {"name": name, "title": f"{noun} {name}"})


async def plugin_records_listed(stack: TaiStack, token: str | None, noun: str) -> dict[str, dict[str, Any]]:
    """The fixture plugin's ``noun`` records in ``token``'s reach, by name."""
    return {row["name"]: row for row in await mcp_answer(stack, token, f"e2e_{noun}_list", {})}


async def create_team_thing(stack: TaiStack, kind_key: str, maker: SeededKey, name: str) -> str:
    """Create a record of ``name`` of the team-thing kind ``kind_key`` as ``maker``'s key, private to its account.

    Answers the name the record is kept under."""
    api = as_key(stack, maker)
    if kind_key == TEMPLATE_KIND_KEY:
        await api.post("/api/agents", json={"name": name, "kind": FAKE_KIND, "instructions": "Answer in one line."})
    elif kind_key == BOARD_KIND_KEY:
        await create_plugin_record(stack, maker.token, "board", name)
    else:
        return await make_owned(stack, _KINDS_BY_KEY[kind_key], maker, name)
    return name


async def told_once(reader: ApiClient, message: str, *, deadline: float) -> dict[str, Any]:
    """The one record of ``reader``'s feed whose message is ``message``, waited for up to ``deadline`` seconds."""

    async def landed() -> list[dict[str, Any]]:
        return await notifications_with_message(reader, message)

    (record,) = await wait_for_async(landed, deadline=deadline, message=f"the feed never held {message!r}")
    return record


def transfer_told(by: str, whose: str, noun: str, name: str, receiver: str, transferred_at: str) -> str:
    """The former owner's notification of a transfer, ``transferred_at`` as the route answers it.

    ``whose`` is ``your`` to a person and ``<name>'s`` for a service principal; the text carries the time in the
    form the transfer's record writes it, whatever form the route serialised it in."""
    at = datetime.fromisoformat(transferred_at).isoformat()
    return f"{by} transferred {whose} {noun} {name} to {receiver} at {at}."


def two_principals_of_a_member() -> tuple[str, str]:
    """The ownership stack's member of two principals, editors the stack holds from its boot: both principals."""
    first, second = OWNERSHIP_MEMBERS["e2e-own-two"]
    return first, second
