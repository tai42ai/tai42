"""The ownership chokepoint's administrator door as a scenario drives it, the existence view and its three acts, and the
chokepoint's refusal of a record out of the caller's reach."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote, urlencode

from tai42_e2e.httpapi import ApiClient

#: The existence view's path; each act is a route under it, keyed by the kind's key and the record's name.
TEAM_THINGS_PATH = "/api/ownership/team-things"

#: The administrator's three acts on one record.
TeamThingAct = Literal["transfer", "disable", "enable"]


def out_of_reach(noun: str, name: str) -> str:
    """The refusal of an act on a record the caller may not reach, or that is not there."""
    return f"{noun} {name} is not yours or does not exist"


def team_things_query(
    *, owners: list[str] | None = None, kind: str | None = None, after: dict[str, str] | None = None
) -> str:
    """The view's path with its query: ``owner`` once per owner, ``kind``, and a previous page's ``next``."""
    pairs = [("owner", owner) for owner in owners or []]
    if kind is not None:
        pairs.append(("kind", kind))
    if after is not None:
        pairs += [("after_kind", after["kind"]), ("after_name", after["name"])]
    return f"{TEAM_THINGS_PATH}?{urlencode(pairs)}" if pairs else TEAM_THINGS_PATH


async def team_things_page(
    api: ApiClient,
    *,
    owners: list[str] | None = None,
    kind: str | None = None,
    after: dict[str, str] | None = None,
    expect: int = 200,
) -> dict[str, Any]:
    """One page of the view as ``api``'s caller reads it."""
    return await api.get(team_things_query(owners=owners, kind=kind, after=after), expect=expect)


async def team_things_rows(api: ApiClient, *, owners: list[str], kind: str | None = None) -> list[dict[str, Any]]:
    """Every row of the view over ``owners``, page after page until a page names no ``next``."""
    rows: list[dict[str, Any]] = []
    after: dict[str, str] | None = None
    while True:
        page = await team_things_page(api, owners=owners, kind=kind, after=after)
        rows += page["items"]
        if page["next"] is None:
            return rows
        after = page["next"]


async def act_on_team_thing(
    api: ApiClient, kind: str, name: str, act: TeamThingAct, *, to: str | None = None, expect: int = 200
) -> dict[str, Any]:
    """The administrator's ``act`` on the ``kind`` record ``name``; a transfer goes to ``to``, the caller by default."""
    body = {} if to is None else {"to": to}
    path = f"{TEAM_THINGS_PATH}/{quote(kind, safe='')}/{quote(name, safe='/')}/{act}"
    return await api.post(path, json=body if act == "transfer" else None, expect=expect)


__all__ = [
    "TEAM_THINGS_PATH",
    "TeamThingAct",
    "act_on_team_thing",
    "out_of_reach",
    "team_things_page",
    "team_things_query",
    "team_things_rows",
]
