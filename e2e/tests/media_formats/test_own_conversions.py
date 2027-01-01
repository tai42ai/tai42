"""A member's own conversions: their own to change and to see, held against a preset's delete, gone with the member."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import signed_in_member
from tai42_e2e.member_admin import handle_for_user, remove_member_raw
from tai42_e2e.stack import TaiStack

from ._media_formats_support import (
    OWN,
    PDF,
    create_converting_preset,
    declare,
    defaults_by_tool,
    exported_conversions,
    listed,
    remove,
    set_default,
    share_with_everyone,
)

pytestmark = pytest.mark.needs(
    "kind:accounts",
    "mutable",
    "probe-tools",
    "setting:router:backup",
    "setting:router:media_formats",
    "setting:seeded-access-control",
)


async def _delete_holders(api: ApiClient, preset: str) -> list[str]:
    """What the caller is told holds ``preset`` against its delete, by the preview and by the refusal alike."""
    preview = await api.get(f"/api/presets/{preset}/referees?action=delete")
    refused: dict[str, Any] = await api.delete(f"/api/presets/{preset}", expect=409)
    assert refused["holders"] == preview["holders"]
    return [holder["summary"] for holder in preview["holders"]]


async def test_a_member_keeps_conversions_of_their_own_that_no_colleague_sees(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    root = bridge_stack[0].api()
    member_id, member = await signed_in_member(bridge_stack[0], root, uniq)
    colleague_id, colleague = await signed_in_member(bridge_stack[0], root, uniq)
    preset = uniq("converter")
    await create_converting_preset(member, preset)

    declared = await declare(member, OWN, preset, PDF)
    assert (declared["owner"], declared["is_default"], declared["in_reach"]) == (member_id, True, True)
    assert (await declare(member, OWN, "e2e_convert_counted", PDF))["is_default"] is False
    assert (await set_default(member, OWN, "e2e_convert_counted", PDF))["is_default"] is True
    assert await defaults_by_tool(member, PDF, owner=member_id) == {preset: False, "e2e_convert_counted": True}

    for other in (colleague, root):
        assert await listed(other, owner=member_id) == []
    assert await listed(colleague, owner=colleague_id) == []

    await remove(member, OWN, "e2e_convert_counted", PDF)
    assert await defaults_by_tool(member, PDF, owner=member_id) == {preset: True}
    await remove(member, OWN, preset, PDF)
    assert await listed(member, owner=member_id) == []


async def test_a_preset_a_conversion_of_ones_own_names_is_deleted_once_the_conversion_is_removed(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    _, member = await signed_in_member(bridge_stack[0], bridge_stack[0].api(), uniq)
    preset = uniq("converter")
    await create_converting_preset(member, preset)
    await declare(member, OWN, preset, PDF)

    assert await _delete_holders(member, preset) == [f"your conversion PDF to Text uses {preset!r}"]

    await remove(member, OWN, preset, PDF)
    await member.delete(f"/api/presets/{preset}")


async def test_a_colleague_s_conversion_on_a_shared_preset_is_told_as_a_number(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    root = bridge_stack[0].api()
    _, member = await signed_in_member(bridge_stack[0], root, uniq)
    _, colleague = await signed_in_member(bridge_stack[0], root, uniq)
    preset = uniq("converter")
    await create_converting_preset(member, preset)
    await share_with_everyone(member, preset)
    await declare(colleague, OWN, preset, PDF)

    assert await _delete_holders(member, preset) == [f"1 conversion of others uses {preset!r}; only they can remove it"]

    await remove(colleague, OWN, preset, PDF)
    await member.delete(f"/api/presets/{preset}")


async def test_a_removed_member_leaves_no_conversion_behind(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    root = bridge_stack[0].api()
    member_id, member = await signed_in_member(bridge_stack[0], root, uniq)
    colleague_id, colleague = await signed_in_member(bridge_stack[0], root, uniq)
    for each in (member, colleague):
        await declare(each, OWN, "e2e_convert_to_text", PDF)

    async def owners() -> set[str | None]:
        return {row["owner"] for row in await exported_conversions(root)}

    assert {None, member_id, colleague_id} <= await owners()

    removed = await remove_member_raw(root, await handle_for_user(root, member_id), owned="delete")
    assert removed.status_code == 200, removed.text
    standing = await owners()
    assert member_id not in standing
    assert {None, colleague_id} <= standing
