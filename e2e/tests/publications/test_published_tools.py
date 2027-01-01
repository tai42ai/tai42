"""The tools a published page calls, as a visitor with no key calls them.

``POST /_tai42/tools/<tool>`` on a published host, over ``sessions_stack`` (access control on):

- a tool the publication lists runs as the key its settings name, at its address and at a version's preview address,
  each call a row of the runs index: the door ``published-tools``, the owner and the key;
- a publication made by a signed-in owner with no key runs its tools as the owner's account;
- a tool the publication does not list answers ``404`` until a save lists it;
- arguments the tool refuses answer ``400``, and the tool's own failure ``500`` with its text;
- after a transfer a call answers ``404`` until the new owner's save names what the tools run as, then runs as them.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.publications import (
    create_publication,
    publication_name,
    publication_path,
    publish_upload,
    save_settings,
    visit,
)
from tai42_e2e.runs_index import listed
from tai42_e2e.session_setup import account, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:publishing",
    "kind:identity",
    "kind:accounts",
    "kind:tool_runs",
    "setting:seeded-access-control",
    "probe-tools",
)

#: A probe tool that answers the ``payload`` it is given, and one that fails with the ``message`` it is given.
_ECHO = "e2e_echo"
_FAIL = "e2e_fail"

_PAGE = {"index.html": b"<h1>A page that calls tools</h1>"}


async def _published(api: ApiClient, name: str, **settings: Any) -> dict[str, Any]:
    """The live version of a new publication ``name`` made under ``settings``, one page its content."""
    await create_publication(api, name, "files", **settings)
    return await publish_upload(api, name, _PAGE)


async def _call(stack: TaiStack, address: str, tool: str, **arguments: Any) -> httpx.Response:
    """The answer a visitor's call of ``tool`` gets at the published ``address``."""
    return await visit(stack, f"{address}/_tai42/tools/{tool}", method="POST", json=arguments)


def _assert_echoed(answer: httpx.Response, payload: str) -> None:
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"data": payload}


def _assert_no_such_tool(answer: httpx.Response) -> None:
    assert answer.status_code == 404, answer.text
    assert answer.json() == {"error": "no such tool"}


async def _published_calls(reader: ApiClient, count: int) -> list[tuple[str, str, str | None]]:
    """The tool, the principal and the key of each of the ``count`` published calls ``reader`` lists in the runs
    index, once it lists them."""

    async def served() -> list[dict[str, Any]] | None:
        rows = [row for row in await listed(reader) if row["door"] == "published-tools"]
        return rows if len(rows) >= count else None

    rows = await wait_for_async(served, deadline=30.0, message=f"the runs index never listed {count} published calls")
    return [(row["tool"], row["principal"], row["key"]) for row in rows]


async def test_a_listed_tool_runs_with_the_key_at_the_address_and_at_a_preview(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_stack
    key = person_key(stack, uniq)
    owner = key.api(stack.base_url())
    version = await _published(owner, publication_name(uniq), tools=[_ECHO], runs_as=key.key_id)

    _assert_echoed(await _call(stack, version["address"], _ECHO, payload="at the address"), "at the address")
    _assert_echoed(await _call(stack, version["preview_address"], _ECHO, payload="at a preview"), "at a preview")

    assert await _published_calls(owner, 2) == [(_ECHO, key.owner_id, key.key_id)] * 2


async def test_a_signed_in_owner_with_no_key_has_the_tools_run_as_their_account(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner_id, owner = await account(sessions_stack, uniq)
    name = publication_name(uniq)
    version = await _published(owner, name, tools=[_ECHO])
    assert (await owner.get(publication_path(name)))["runs_as"] == owner_id

    _assert_echoed(await _call(sessions_stack, version["address"], _ECHO, payload="as the owner"), "as the owner")

    assert await _published_calls(owner, 1) == [(_ECHO, owner_id, None)]


async def test_a_tool_the_publication_does_not_list_is_refused_until_a_save_lists_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, owner = await account(sessions_stack, uniq)
    name = publication_name(uniq)
    address = (await _published(owner, name, tools=[_FAIL]))["address"]

    _assert_no_such_tool(await _call(sessions_stack, address, _ECHO, payload="unlisted"))

    await save_settings(owner, name, tools=[_FAIL, _ECHO])
    _assert_echoed(await _call(sessions_stack, address, _ECHO, payload="listed"), "listed")


async def test_refused_arguments_and_a_tools_failure_answer_with_their_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, owner = await account(sessions_stack, uniq)
    address = (await _published(owner, publication_name(uniq), tools=[_ECHO, _FAIL]))["address"]

    refused = await _call(sessions_stack, address, _ECHO)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"].startswith(f"Error calling tool '{_ECHO}': invalid arguments: "), refused.text

    failed = await _call(sessions_stack, address, _FAIL, message="the probe is broken")
    assert failed.status_code == 500, failed.text
    assert "the probe is broken" in failed.json()["error"], failed.text


async def test_after_a_transfer_the_tools_run_once_the_new_owner_names_what_they_run_as(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_stack
    _, owner = await account(stack, uniq)
    new_owner_id, new_owner = await account(stack, uniq)
    name = publication_name(uniq)
    address = (await _published(owner, name, tools=[_ECHO]))["address"]
    _assert_echoed(await _call(stack, address, _ECHO, payload="before"), "before")

    await act_on_team_thing(stack.api(), "publications", name, "transfer", to=new_owner_id)

    _assert_no_such_tool(await _call(stack, address, _ECHO, payload="between"))
    moved = await new_owner.get(publication_path(name))
    assert (moved["owner"], moved["runs_as"], moved["settings"]["tools"]) == (new_owner_id, None, [_ECHO]), moved

    saved = await save_settings(new_owner, name, runs_as=None)
    assert (saved["runs_as"], saved["tools"]) == (new_owner_id, [_ECHO]), saved
    _assert_echoed(await _call(stack, address, _ECHO, payload="after"), "after")
    assert await _published_calls(new_owner, 1) == [(_ECHO, new_owner_id, None)]
