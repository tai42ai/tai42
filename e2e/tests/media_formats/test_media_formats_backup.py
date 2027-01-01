"""Both kinds of list in a backup: exported, taken out, and restored beside what stands."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.keys import signed_in_member
from tai42_e2e.stack import TaiStack

from ._media_formats_support import (
    FOR_EVERYONE,
    JPEG,
    OWN,
    PNG,
    declare,
    defaults_by_tool,
    export_media_formats,
    exported_conversions,
    remove,
)

pytestmark = pytest.mark.needs(
    "kind:accounts",
    "mutable",
    "probe-tools",
    "setting:router:backup",
    "setting:router:media_formats",
    "setting:seeded-access-control",
)


async def test_a_restore_under_skip_brings_every_row_back_and_leaves_a_standing_default(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    root = bridge_stack[0].api()
    member_id, member = await signed_in_member(bridge_stack[0], root, uniq)
    for api, conversions in ((root, FOR_EVERYONE), (member, OWN)):
        await declare(api, conversions, "e2e_convert_to_text", PNG)
        await declare(api, conversions, "e2e_convert_counted", PNG, make_default=True)
    await declare(member, OWN, "e2e_convert_to_text", JPEG)
    await declare(member, OWN, "e2e_convert_counted", JPEG, make_default=True)

    document = await export_media_formats(root)
    exported = await exported_conversions(root)
    assert {row["owner"] for row in exported} == {None, member_id}

    # In each list the pair's default goes and the tool left takes its place; the member's second pair goes whole.
    for api, conversions in ((root, FOR_EVERYONE), (member, OWN)):
        await remove(api, conversions, "e2e_convert_counted", PNG)
    await remove(member, OWN, "e2e_convert_counted", JPEG)
    await remove(member, OWN, "e2e_convert_to_text", JPEG)

    restored = await root.post(
        "/api/backup/import", json={"document": document, "sections": ["media_formats"], "mode": "skip"}
    )
    assert restored["ok"], restored
    report = restored["sections"]["media_formats"]
    assert (report["created"], report["updated"], report["errors"]) == (4, 0, []), report

    def but_the_default(rows: list[dict]) -> list[dict]:
        return [{name: value for name, value in row.items() if name != "is_default"} for row in rows]

    assert but_the_default(await exported_conversions(root)) == but_the_default(exported)
    standing = {"e2e_convert_to_text": True, "e2e_convert_counted": False}
    assert await defaults_by_tool(root, PNG, owner=None) == standing
    assert await defaults_by_tool(member, PNG, owner=member_id) == standing
    assert await defaults_by_tool(member, JPEG, owner=member_id) == {
        "e2e_convert_to_text": False,
        "e2e_convert_counted": True,
    }
