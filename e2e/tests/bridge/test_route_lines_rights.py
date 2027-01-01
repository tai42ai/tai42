"""Who sets which files a route converts, by the API and by the command alike.

Whoever may save the route sets its lines: a role that edits routes and nothing else does; a reader, and a scoped key
short of a row for either save, are refused; another's route, shared or not, is a route that is not there.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.api_routes import api_route
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.keys import SCOPE, mint_key_for, mint_owned, provision_human, signed_in_member
from tai42_e2e.principals import PRINCIPALS_PATH
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_refusal, run_tai

from ..access_control._rbac_support import create_role  # noqa: TID252 the roles' own door
from ..agent_templates._conversions_support import PDF_TO_TEXT  # noqa: TID252 the same conversions
from ..media_formats._media_formats_support import PDF, PNG, TEXT  # noqa: TID252 the media formats' own names
from ._bridge_support import BridgeHarness
from ._conversion_route_support import PDF_TO_PNG, Line, slug

pytestmark = pytest.mark.needs(
    "cli",
    "kind:accounts",
    "kind:identity",
    "mutable",
    "probe-tools",
    "setting:conversations",
    "setting:router:media_formats",
    "setting:seeded-access-control",
)

_PLACES = "/api/media-formats/places"


def _place(route: str) -> str:
    return f"{_PLACES}/routes/{route}"


async def _route_of(api: ApiClient, uniq: Callable[[str], str], runs_as: str) -> str:
    """A route of the caller's with no line; its name."""
    route = slug(uniq, "rights-route")
    await api_route(api, route, "tool", "e2e_record", runs_as)
    return route


async def _listed_place(api: ApiClient, route: str) -> dict[str, Any]:
    """The row of ``route`` among the places the caller lists."""
    (row,) = [row for row in (await api.get(_PLACES))["items"] if (row["kind"], row["name"]) == ("routes", route)]
    return row


def _lines(place: dict[str, Any]) -> list[Line]:
    return [{end: each[end] for end in ("from_format", "to_format")} for each in place["conversions"]]


async def _sets_the_lines(stack: TaiStack, token: str, cwd: Path, route: str) -> None:
    """``token``'s caller sets the lines of ``route`` by the API, then others by the command, and reads each set."""
    api = stack.api().with_token(token)
    saved = await api.put(_place(route), json={"conversions": [PDF_TO_TEXT]})
    assert _lines(saved) == _lines(await _listed_place(api, route)) == [PDF_TO_TEXT]
    command = ("media-formats", "places", "set", "routes", route, "--convert", f"{PDF}:{PNG}")
    saved = cli_json(run_tai(stack.base_url(), token, cwd, *command))
    assert _lines(saved) == _lines(await _listed_place(api, route)) == [PDF_TO_PNG]


async def _refused(stack: TaiStack, token: str, cwd: Path, route: str) -> tuple[int, str]:
    """What ``token``'s caller is refused the lines of ``route`` with, the same by the API and by the command."""
    api = stack.api().with_token(token)
    status, error = await refusal_of(api, "PUT", _place(route), json={"conversions": [PDF_TO_TEXT]})
    command = ("media-formats", "places", "set", "routes", route, "--convert", f"{PDF}:{TEXT}")
    assert cli_refusal(run_tai(stack.base_url(), token, cwd, *command), status) == error
    return status, error


async def test_a_role_that_edits_routes_and_nothing_else_sets_its_own_route_s_lines(
    bridge: BridgeHarness, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    root = bridge.stack.api()
    role = slug(uniq, "route-editor")
    await create_role(root, name=role, base_tier="editor", grants={"conversations": "write"})
    member, _session = await provision_human(bridge.stack, root, uniq, role=role)
    key_id, token = await mint_key_for(root, uniq, member)
    route = await _route_of(root.with_token(token), uniq, key_id)

    await _sets_the_lines(bridge.stack, token, tmp_path, route)


async def test_a_reader_s_save_is_refused_on_a_route_they_read(
    bridge: BridgeHarness, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    root = bridge.stack.api()
    owner = person_key(bridge.stack, uniq)
    api = owner.api(bridge.stack.base_url())
    route = await _route_of(api, uniq, owner.key_id)
    reader, _session = await provision_human(bridge.stack, root, uniq, role="viewer")
    _key_id, token = await mint_key_for(root, uniq, reader)
    await api.post(f"/api/conversations/{route}/share", json={"with": [reader]})

    status, error = await _refused(bridge.stack, token, tmp_path, route)

    # The save's own check refused them, not the door, which every role reaches.
    assert (status, error.partition(":")[0]) == (403, "access denied")
    assert (await _listed_place(root.with_token(token), route))["editable"] is False
    assert _lines(await _listed_place(api, route)) == []


async def test_a_scoped_key_needs_a_row_for_the_lines_save_and_one_for_the_route_s_own(
    bridge: BridgeHarness, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    root = bridge.stack.api()
    _member, account = await signed_in_member(bridge.stack, root, uniq)
    runs_as, neither = await mint_owned(account, uniq)
    route = await _route_of(account, uniq, runs_as)
    lines_save, route_save = slug(uniq, "lines-save"), slug(uniq, "route-save")
    await root.post("/api/auth/scopes", json={"scope_id": lines_save, "url": _place(route)})
    await root.post("/api/auth/scopes", json={"scope_id": route_save, "url": f"/api/conversations/{route}"})
    _key_id, lines_alone = await mint_owned(account, uniq, scopes=[SCOPE, lines_save])
    _key_id, both = await mint_owned(account, uniq, scopes=[SCOPE, lines_save, route_save])

    assert await _refused(bridge.stack, neither, tmp_path, route) == (403, "Forbidden")
    assert await _refused(bridge.stack, lines_alone, tmp_path, route) == (403, "access denied: insufficient scope")
    assert _lines(await _listed_place(account, route)) == []
    await _sets_the_lines(bridge.stack, both, tmp_path, route)


async def test_another_s_shared_route_is_listed_without_the_right_to_edit_and_its_save_finds_no_route(
    bridge: BridgeHarness, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    owner, colleague = person_key(bridge.stack, uniq), person_key(bridge.stack, uniq)
    api = owner.api(bridge.stack.base_url())
    route = await _route_of(api, uniq, owner.key_id)
    await api.post(f"/api/conversations/{route}/share", json={"with": [colleague.owner_id]})
    owner_name = uniq("Route Owner")
    await bridge.stack.api().put(f"{PRINCIPALS_PATH}/{owner.owner_id}", json={"display_name": owner_name})

    row = await _listed_place(colleague.api(bridge.stack.base_url()), route)
    assert (row["owner"], row["owner_display_name"], row["editable"]) == (owner.owner_id, owner_name, False)
    assert (await _listed_place(api, route))["editable"] is True

    absent = slug(uniq, "no-route")
    for name in (route, absent):
        refused = await _refused(bridge.stack, colleague.token, tmp_path, name)
        assert refused == (404, f"route {name} is not yours or does not exist")
    assert _lines(await _listed_place(api, route)) == []
