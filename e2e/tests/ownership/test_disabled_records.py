"""A disabled record: used by nobody, read by its owner alone, and used again once enabled.

Over ``ownership_stack`` (access control on, the fixture plugin's owned kinds loaded), an administrator disables
another maker's record:

- the preset's and the plugin board's use, called through MCP as the maker's key, is refused with the tool error
  ``<kind> <name> is disabled`` (the board's raised inside its tool) and runs again once enabled;
- the hook's and the trigger link's fire is refused in its door's form with the same text;
- a disabled stored file's content is served to its owner and refused ``409`` to a sharee, absent from the
  sharee's list, and listed and served again once enabled;
- a disabled record its owner shares stays in the view and is enabled from it, then leaves the view.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing, team_things_rows

from ._ownership_support import (
    BOARD_KIND_KEY,
    FILES,
    HOOKS,
    PRESETS,
    TRIGGER_LINKS,
    as_key,
    create_owned,
    create_plugin_record,
    mcp_answer,
    mcp_refusal,
    seed_principal,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs("kind:identity", "kind:accounts", "setting:seeded-access-control", "probe-tools")


async def test_a_disabled_preset_and_board_are_refused_at_their_use_and_used_again_once_enabled(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    preset, board = slug(uniq, "disabled-preset"), slug(uniq, "disabled-board")
    await create_owned(stack, PRESETS, maker, preset)
    await create_plugin_record(stack, maker.token, "board", board)
    await act_on_team_thing(admin.key, PRESETS.kind_key, preset, "disable")
    await act_on_team_thing(admin.key, BOARD_KIND_KEY, board, "disable")

    assert f"preset {preset} is disabled" in await mcp_refusal(stack, maker.token, preset, {})
    assert f"board {board} is disabled" in await mcp_refusal(stack, maker.token, "e2e_board_use", {"name": board})

    await act_on_team_thing(admin.key, PRESETS.kind_key, preset, "enable")
    await act_on_team_thing(admin.key, BOARD_KIND_KEY, board, "enable")
    await mcp_answer(stack, maker.token, preset, {})
    assert (await mcp_answer(stack, maker.token, "e2e_board_use", {"name": board}))["used"] is True


async def test_a_disabled_hook_and_trigger_link_refuse_their_fire(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    api = as_key(stack, maker)
    topic = slug(uniq, "disabled-hook")
    await create_owned(stack, HOOKS, maker, topic)
    link_name = slug(uniq, "disabled-link")
    link = await TRIGGER_LINKS.create(api, link_name, maker.key_id, {"topic": topic}, 200)
    public = ApiClient(stack.origin())

    await act_on_team_thing(admin.key, TRIGGER_LINKS.kind_key, link_name, "disable")
    refused = await public.request_raw("GET", f"/trigger/{link['token']}")
    assert refused.status_code == 503, refused.text
    assert refused.json() == {"status": "rejected", "error": f"trigger link {link_name} is disabled"}, refused.text

    await act_on_team_thing(admin.key, HOOKS.kind_key, topic, "disable")
    refused = await public.request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert refused.status_code == 503, refused.text
    assert refused.json() == {"status": "rejected", "topic": topic, "error": f"hook {topic} is disabled"}, refused.text

    await act_on_team_thing(admin.key, HOOKS.kind_key, topic, "enable")
    fired = await public.request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text


async def test_a_disabled_stored_file_is_its_owner_s_alone_until_enabled(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker, sharee = seed_principal(stack, uniq), seed_principal(stack, uniq)
    maker_api, sharee_api = as_key(stack, maker), as_key(stack, sharee)
    name = slug(uniq, "disabled-file")
    await create_owned(stack, FILES, maker, name)
    await act_on_team_thing(admin.key, FILES.kind_key, name, "disable")
    await FILES.share(maker_api, name, [sharee.owner_id])

    content = f"{FILES.resource(name)}/content"
    assert (await maker_api.request_raw("GET", content)).status_code == 200
    refused = await sharee_api.request_raw("GET", content)
    assert (refused.status_code, refused.json()) == (409, {"error": f"file {name} is disabled"}), refused.text
    assert name not in await FILES.listed(sharee_api)

    await act_on_team_thing(admin.key, FILES.kind_key, name, "enable")
    assert name in await FILES.listed(sharee_api)
    assert (await sharee_api.request_raw("GET", content)).status_code == 200


async def test_a_disabled_record_its_owner_shares_stays_in_the_view_until_enabled(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = await sign_in_person(stack, uniq, role="editor")
    name = slug(uniq, "shared-disabled")
    await PRESETS.create(maker.account, name, None, {}, 200)
    await act_on_team_thing(admin.key, PRESETS.kind_key, name, "disable")
    await PRESETS.share(maker.account, name, "*")

    rows = await team_things_rows(admin.key, owners=[maker.principal], kind=PRESETS.kind_key)
    assert rows == [{"name": name, "kind": PRESETS.kind_key, "owner": maker.principal, "enabled": False}]

    await act_on_team_thing(admin.key, PRESETS.kind_key, name, "enable")

    assert await team_things_rows(admin.key, owners=[maker.principal], kind=PRESETS.kind_key) == []
