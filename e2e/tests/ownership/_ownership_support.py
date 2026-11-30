"""The ownership set's principals and its table of owned kinds.

A principal here is an editor-role account holding a seeded key: the key acts as its principal,
and the set reads every act's owner against the account, never the key. Where an accounts
provider serves logins, a principal is signed in instead: its account session and a key it
mints. Each owned kind is driven through its own family's routes — its create, its list (the
caller's reach), its share and unshare — from one table, so every case runs on every kind the
same way. Named ``_ownership_support`` so its basename never collides with another suite's helper
module under prepend import mode.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_owned, provision_human
from tai42_e2e.seeding import SeededKey, seed_another_key, seed_editor_principal
from tai42_e2e.stack import TaiStack

# A cadence far enough out that a schedule the table creates never fires during a case.
_IDLE_INTERVAL_SECONDS = 3600


def seed_principal(stack: TaiStack, uniq: Callable[[str], str]) -> SeededKey:
    """Seed an editor-role account and its first key."""
    return seed_editor_principal(
        stack.infra, stack.resources, owner_id=slug(uniq, "owner"), key_id=slug(uniq, "owner-key")
    )


def seed_second_key(stack: TaiStack, principal: SeededKey, uniq: Callable[[str], str]) -> SeededKey:
    """Seed another key of ``principal``'s account."""
    return seed_another_key(stack.infra, stack.resources, principal, key_id=slug(uniq, "second-key"))


def as_key(stack: TaiStack, key: SeededKey) -> ApiClient:
    """A client of ``stack`` authenticated as ``key``."""
    return key.api(stack.base_url())


def slug(uniq: Callable[[str], str], prefix: str) -> str:
    """A unique name usable where a route, topic, key or principal id is: no ``_``."""
    return uniq(prefix).replace("_", "-")


def out_of_reach(noun: str, name: str) -> str:
    """The refusal of an act on a record the caller may not reach."""
    return f"{noun} {name} is not yours or does not exist"


@dataclass(frozen=True)
class SignedInPerson:
    """A signed-in principal: its account session and one key of its own."""

    principal: str
    account: ApiClient
    key_id: str
    key: ApiClient


async def sign_in_person(stack: TaiStack, uniq: Callable[[str], str], *, role: str) -> SignedInPerson:
    """Invite a ``role`` principal through the accounts provider, sign it in, and mint it a key of its own.

    An administrator's ``*`` key is an administrator's key; a member's is a restricted key."""
    root = stack.api(port=stack.port_a)
    principal, session = await provision_human(stack, root, uniq, role=role)
    account = root.with_token(session)
    key_id, raw = await mint_owned(account, uniq, scopes=["*"] if role == "admin" else None)
    return SignedInPerson(principal=principal, account=account, key_id=key_id, key=root.with_token(raw))


async def notifications_with_message(reader: ApiClient, message: str) -> list[dict[str, Any]]:
    """The records of ``reader``'s notifications feed whose message is ``message``."""
    listing = (await reader.get("/api/notifications"))["notifications"]
    return [record for record in listing if record["message"] == message]


@dataclass(frozen=True)
class OwnedKindDoors:
    """One owned kind as its routes serve it.

    ``create`` writes the record ``name`` (naming ``runs_as`` where given, and the extra body
    fields given), answering the reply of the status ``expect`` names; ``reads_whole_body`` is
    whether the create validates every field of its body (the stored file's upload reads its own
    fields alone); ``listed`` answers the rows of the caller's reach by name, each the
    row its list serves;
    ``resource`` is the path of the record's own family, under which its ``/share`` and
    ``/unshare`` acts sit.
    """

    noun: str
    fires_later: bool
    reads_whole_body: bool
    create: Callable[[ApiClient, str, str | None, dict[str, Any], int], Awaitable[Any]]
    listed: Callable[[ApiClient], Awaitable[dict[str, dict[str, Any]]]]
    resource: Callable[[str], str]

    async def share(self, api: ApiClient, name: str, share_with: list[str] | str, *, expect: int = 200) -> Any:
        """The owner's share act on ``name``."""
        return await api.post(f"{self.resource(name)}/share", json={"with": share_with}, expect=expect)

    async def unshare(self, api: ApiClient, name: str, *, expect: int = 200) -> Any:
        """The owner's unshare act on ``name``."""
        return await api.post(f"{self.resource(name)}/unshare", expect=expect)


def _with_runs_as(body: dict[str, Any], runs_as: str | None, extra: dict[str, Any]) -> dict[str, Any]:
    return {**body, **({} if runs_as is None else {"runs_as": runs_as}), **extra}


async def _create_schedule(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {
        "tool_name": "e2e_record",
        "tool_kwargs": {"key": name, "value": "fired"},
        "cadence": {"kind": "interval", "every": _IDLE_INTERVAL_SECONDS},
        "schedule_name": name,
    }
    return await api.post("/api/schedules", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_schedules(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in await api.get("/api/schedules")}


async def _create_hook(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {"name": name, "topic": name, "tool": "e2e_record", "tool_kwargs": {"key": name, "value": "fired"}}
    return await api.post("/api/hooks", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_hooks(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in (await api.get("/api/hooks"))["items"]}


async def _create_trigger_link(
    api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int
) -> Any:
    body = {"name": name, "topic": name, "ttl_seconds": None}
    return await api.post("/api/hooks/trigger-links", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_trigger_links(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in (await api.get("/api/hooks/trigger-links"))["items"]}


async def _create_route(api: ApiClient, name: str, runs_as: str | None, extra: dict[str, Any], expect: int) -> Any:
    body = {"door": "api:conversations-messages", "target_kind": "tool", "target_name": "e2e_door_context"}
    return await api.post(f"/api/conversations/{name}", json=_with_runs_as(body, runs_as, extra), expect=expect)


async def _listed_routes(api: ApiClient) -> dict[str, dict[str, Any]]:
    return {row["route_name"]: row for row in (await api.get("/api/conversations"))["items"]}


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


SCHEDULES = OwnedKindDoors("schedule", True, True, _create_schedule, _listed_schedules, lambda n: f"/api/schedules/{n}")
HOOKS = OwnedKindDoors("hook", True, True, _create_hook, _listed_hooks, lambda n: f"/api/hooks/{n}")
TRIGGER_LINKS = OwnedKindDoors(
    "trigger link", True, True, _create_trigger_link, _listed_trigger_links, lambda n: f"/api/hooks/trigger-links/{n}"
)
ROUTES = OwnedKindDoors("route", True, True, _create_route, _listed_routes, lambda n: f"/api/conversations/{n}")
PRESETS = OwnedKindDoors("preset", False, True, _create_preset, _listed_presets, lambda n: f"/api/presets/{n}")
FILES = OwnedKindDoors("file", False, False, _create_file, _listed_files, lambda n: f"/api/storage/resources/{n}")

#: Every core owned kind the set drives, by the id its parametrized cases carry.
OWNED_KINDS = {
    "schedule": SCHEDULES,
    "hook": HOOKS,
    "trigger-link": TRIGGER_LINKS,
    "route": ROUTES,
    "preset": PRESETS,
    "file": FILES,
}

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
    return await kind.create(as_key(stack, maker), name, runs_as, extra or {}, expect)


async def run_tool(api: ApiClient, tool: str, arguments: dict[str, Any], *, expect: int = 200) -> Any:
    """Run ``tool`` through the run-tool door and answer its reply."""
    return await api.post("/api/run-tool", json={"tool_name": tool, "arguments": arguments}, expect=expect)
