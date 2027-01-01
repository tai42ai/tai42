"""My things: one read lists all a caller owns, of every kind, and each kind's own route shares it.

``GET /api/ownership/my-things`` over ``access_controlled_doors_stack``, which serves every kind's routes, and over
``ownership_stack``, which holds sessions and connections and answers ``OWNERSHIP_VIEW_PAGE_SIZE`` rows a page:

- every registered kind is told with its noun and the share route it has, on every page;
- a record is its owner's row alone, named as its kind's routes address it, and is shared and unshared at the two
  paths its row carries;
- the rows run page after page in the order of kind and name, a disabled record and a shared connection among them,
  each called what its kind's own list calls it;
- a key reads what it reaches: the sessions it opened alone, beside all else its principal owns.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e.connections import connections_of
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import OWNERSHIP_VIEW_PAGE_SIZE
from tai42_e2e.seeded_records import seed_sandbox_profile, seed_variable
from tai42_e2e.session_setup import opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR

from ._ownership_support import (
    BOARD_KIND_KEY,
    CONNECTORS,
    FILES,
    HOOKS,
    NOTEBOOK_KIND_KEY,
    OWNED_KINDS,
    PRESETS,
    TEMPLATE_KIND_KEY,
    OwnedKindDoors,
    SignedInPerson,
    create_plugin_record,
    form_connection,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:backend",
    "setting:seeded-access-control",
    "store:redis",
    "setting:conversations:redis",
    "probe-tools",
)

#: Every kind the two stacks register: its noun for one and for many, and its share route.
_KINDS: dict[str, tuple[str, str, str | None]] = {
    "agents": ("agent", "agents", "/api/agents/{name}/share"),
    "connections": ("connection", "connections", None),
    "connectors": ("connector", "connectors", "/api/connectors/{connector_id}/share"),
    "e2e-boards": ("board", "boards", None),
    "e2e-notebooks": ("notebook", "notebooks", None),
    "files": ("file", "files", "/api/storage/resources/{resource_id:path}/share"),
    "hooks": ("hook", "hooks", "/api/hooks/{name}/share"),
    "jq-library-files": ("jq library file", "jq library files", "/api/jq-library/files/{key:path}/share"),
    "presets": ("preset", "presets", "/api/presets/{name}/share"),
    "publications": ("publication", "publications", "/api/publications/{name}/share"),
    "routes": ("route", "routes", "/api/conversations/{route_name}/share"),
    "sandbox-profiles": ("sandbox profile", "sandbox profiles", "/api/sandbox/profiles/{name}/share"),
    "schedules": ("schedule", "schedules", "/api/schedules/{schedule_name}/share"),
    "sessions": ("session", "sessions", None),
    "state-templates": ("state template", "state templates", "/api/state-templates/{name}/share"),
    "states": ("state", "states", "/api/states/{name}/share"),
    "trigger-links": ("trigger link", "trigger links", "/api/hooks/trigger-links/{name}/share"),
    "variables": ("variable", "variables", "/api/variables/{name}/share"),
}

_TOLD_KINDS = [
    {"kind": kind, "noun": {"one": one, "many": many}, "share_route": share_route}
    for kind, (one, many, share_route) in _KINDS.items()
]


async def _page(api: ApiClient, query: dict[str, str], *, expect: int = 200) -> dict[str, Any]:
    """One page of the caller's things."""
    path = "/api/ownership/my-things"
    return await api.get(f"{path}?{urlencode(query)}" if query else path, expect=expect)


async def _pages(api: ApiClient, **query: str) -> list[dict[str, Any]]:
    """Every page of the caller's things, each asked for after the ``next`` of the one before."""
    pages = [await _page(api, query)]
    while (after := pages[-1]["next"]) is not None:
        pages.append(await _page(api, {**query, "after_kind": after["kind"], "after_name": after["name"]}))
    return pages


async def _things(api: ApiClient, **query: str) -> list[dict[str, Any]]:
    return [row for page in await _pages(api, **query) for row in page["items"]]


def _row(kind: str, name: str, *, label: str | None = None, path: str | None = None, **told: Any) -> dict[str, Any]:
    """The row of the ``kind`` record ``name``, enabled and private unless ``told`` otherwise; ``path`` its resource."""
    one, many, _share_route = _KINDS[kind]
    return {
        "kind": kind,
        "noun": {"one": one, "many": many},
        "name": name,
        "label": name if label is None else label,
        "enabled": True,
        "shared_with": None,
        "share_path": None if path is None else f"{path}/share",
        "unshare_path": None if path is None else f"{path}/unshare",
        **told,
    }


async def test_every_registered_kind_is_told_with_its_noun_and_its_share_route(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await sign_in_person(access_controlled_doors_stack, uniq, role="editor")

    assert await _page(person.account, {}) == {"kinds": _TOLD_KINDS, "items": [], "next": None}


async def _shared_at_its_row_s_paths(owner: SignedInPerson, other: SignedInPerson, row: dict[str, Any]) -> None:
    """``owner``'s things of the row's kind are ``row`` alone, which is shared and unshared at the paths it carries;
    ``other``, with whom it is shared, owns no row of it."""
    kind = row["kind"]
    assert await _things(owner.account, kind=kind) == [row]

    await owner.account.post(row["share_path"], json={"with": [other.principal]})
    assert await _things(owner.account, kind=kind) == [{**row, "shared_with": [other.principal]}]
    assert await _things(other.account, kind=kind) == []

    await owner.account.post(row["share_path"], json={"with": "*"})
    assert await _things(owner.account, kind=kind) == [{**row, "shared_with": "*"}]

    await owner.account.post(row["unshare_path"])
    assert await _things(owner.account, kind=kind) == [row]


@pytest.mark.parametrize("kind", list(OWNED_KINDS.values()), ids=list(OWNED_KINDS))
async def test_a_record_is_shared_and_unshared_at_the_paths_its_row_carries(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: OwnedKindDoors
) -> None:
    stack = access_controlled_doors_stack
    owner = await sign_in_person(stack, uniq, role=kind.maker_role)
    other = await sign_in_person(stack, uniq, role="editor")
    given = slug(uniq, "mine")
    name = await kind.make(owner.account, given, runs_as=owner.key_id if kind.fires_later else None)

    # A connector is called by its display name, the name given; every other kind by the name it is kept under.
    row = _row(kind.kind_key, name, label=given if kind is CONNECTORS else name, path=kind.resource(name))
    await _shared_at_its_row_s_paths(owner, other, row)


async def test_a_file_in_a_folder_is_shared_at_the_path_its_row_carries(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    owner = await sign_in_person(stack, uniq, role="editor")
    other = await sign_in_person(stack, uniq, role="editor")
    name = await FILES.make(owner.account, f"{slug(uniq, 'folder')}/notes.txt")

    await _shared_at_its_row_s_paths(owner, other, _row("files", name, path=f"/api/storage/resources/{name}"))


@pytest.mark.parametrize("kind", ["variables", "sandbox-profiles"])
async def test_a_variable_and_a_sandbox_profile_are_shared_at_the_paths_their_rows_carry(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], kind: str
) -> None:
    stack = access_controlled_doors_stack
    owner = await sign_in_person(stack, uniq, role="editor")
    other = await sign_in_person(stack, uniq, role="editor")
    name = uniq("mine").upper()
    if kind == "variables":
        seed_variable(stack, name, "a value", owner=owner.principal)
        path = f"/api/variables/{name}"
    else:
        seed_sandbox_profile(stack, name, owner=owner.principal, idle_seconds=600)
        path = f"/api/sandbox/profiles/{name}"

    await _shared_at_its_row_s_paths(owner, other, _row(kind, name, path=path))


async def _session_row(api: ApiClient, session: str) -> dict[str, Any]:
    """The row of ``session``, called by its agent and the moment it opened."""
    view = await api.get(f"/api/sessions/{session}")
    opened_at = datetime.fromisoformat(view["opened_at"]).astimezone(UTC)
    return _row("sessions", session, label=f"{view['agent']} · {opened_at:%Y-%m-%d %H:%M} UTC")


@pytest.mark.needs("setting:agent-kind:e2e-fake-kind")
async def test_all_a_person_owns_is_read_page_after_page(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    person = await sign_in_person(stack, uniq, role="admin")
    api = person.account
    presets = sorted([slug(uniq, "mine"), slug(uniq, "mine"), slug(uniq, "mine")])
    for preset in presets:
        await PRESETS.make(api, preset)
    await act_on_team_thing(admin.key, PRESETS.kind_key, presets[1], "disable")
    hook = await HOOKS.make(api, slug(uniq, "mine"), runs_as=person.key_id)
    called = slug(uniq, "mine")
    connector = await CONNECTORS.make(api, called)
    board = slug(uniq, "mine")
    await create_plugin_record(stack, person.token, "board", board)
    notebook = slug(uniq, "mine")
    await create_plugin_record(stack, person.token, "notebook", notebook)
    agent = await template(api, uniq)
    session = await opened(api, agent)
    connection = await form_connection(api, "e2e-my-things-token")
    await api.post(f"/api/connections/{connection}/share", json={"with": "*"})
    try:
        (held,) = [item for item in await connections_of(api, SIGNIN_CONNECTOR) if item["connection_id"] == connection]
        assert held["account_identity"] is None, held
        expected = [
            _row(TEMPLATE_KIND_KEY, agent, path=f"/api/agents/{agent}"),
            _row("connections", connection, label=held["connector_display_name"], shared_with="*"),
            _row("connectors", connector, label=called, path=f"/api/connectors/{connector}"),
            _row(BOARD_KIND_KEY, board),
            _row(NOTEBOOK_KIND_KEY, notebook),
            _row("hooks", hook, path=f"/api/hooks/{hook}"),
            _row("presets", presets[0], path=f"/api/presets/{presets[0]}"),
            _row("presets", presets[1], path=f"/api/presets/{presets[1]}", enabled=False),
            _row("presets", presets[2], path=f"/api/presets/{presets[2]}"),
            await _session_row(api, session),
        ]

        pages = await _pages(api)

        assert [row for page in pages for row in page["items"]] == expected
        assert [len(page["items"]) for page in pages] == [OWNERSHIP_VIEW_PAGE_SIZE] * (
            len(expected) // OWNERSHIP_VIEW_PAGE_SIZE
        )
        assert [page["kinds"] for page in pages] == [_TOLD_KINDS] * len(pages)
        assert await _things(api, kind="presets") == [row for row in expected if row["kind"] == "presets"]
    finally:
        await api.delete(f"/api/connections/{connection}")


@pytest.mark.needs("setting:agent-kind:e2e-fake-kind")
async def test_a_key_reads_its_own_sessions_beside_all_else_its_principal_owns(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await sign_in_person(ownership_stack, uniq, role="editor")
    agent = await template(person.account, uniq)
    signed_in, by_key = await opened(person.account, agent), await opened(person.key, agent)

    async def read(api: ApiClient) -> set[tuple[str, str]]:
        return {(row["kind"], row["name"]) for row in await _things(api)}

    assert await read(person.account) == {("agents", agent), ("sessions", signed_in), ("sessions", by_key)}
    assert await read(person.key) == {("agents", agent), ("sessions", by_key)}


async def test_a_kind_nobody_registers_is_refused(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    person = await sign_in_person(ownership_stack, uniq, role="editor")

    refused = await _page(person.account, {"kind": "gadgets"}, expect=400)

    assert refused == {"error": "kind gadgets is not a registered kind"}
