"""The conversions for everyone on a running deployment: the first ones, a pair's default, and what is refused.

Each case that writes works on a pair of its own, so the platform's first conversions stand for every case.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.keys import signed_in_member
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_refusal, cli_text, run_tai, table_rows

from ._media_formats_support import (
    FOR_EVERYONE,
    JPEG,
    OWN,
    PDF,
    PNG,
    TEXT,
    create_converting_preset,
    declare,
    defaults_by_tool,
    listed,
    remove,
    set_default,
    share_with_everyone,
)

pytestmark = pytest.mark.needs(
    "kind:accounts",
    "mutable",
    "probe-tools",
    "setting:router:media_formats",
    "setting:tool:document_link_to_text",
    "setting:seeded-access-control",
)

_OFFICE = "application/vnd.openxmlformats-officedocument"
_FIRST_FORMATS = {
    PDF,
    f"{_OFFICE}.wordprocessingml.document",
    f"{_OFFICE}.spreadsheetml.sheet",
    f"{_OFFICE}.presentationml.presentation",
    "text/csv",
}


async def test_the_first_conversions_stand_on_a_fresh_deployment(bridge_stack: tuple[TaiStack, str]) -> None:
    stack, _ = bridge_stack
    first = [row for row in await listed(stack.api(), owner=None) if row["declared_by"] == "platform"]

    assert {row["from_format"] for row in first} == _FIRST_FORMATS
    assert len(first) == len(_FIRST_FORMATS)
    for row in first:
        assert (row["to_format"], row["tool"], row["file_argument"]) == (TEXT, "document_link_to_text", "source"), row
        assert (row["is_default"], row["loaded"], row["in_reach"]) == (True, True, True), row


async def test_a_later_tool_is_the_default_only_where_asked_and_a_removed_default_is_handed_on(
    bridge_stack: tuple[TaiStack, str],
) -> None:
    api = bridge_stack[0].api()

    async def standing() -> dict[str, bool]:
        return await defaults_by_tool(api, PNG, owner=None)

    assert (await declare(api, FOR_EVERYONE, "e2e_convert_to_text", PNG))["is_default"] is True
    assert (await declare(api, FOR_EVERYONE, "e2e_convert_counted", PNG))["is_default"] is False
    await declare(api, FOR_EVERYONE, "e2e_convert_with_query", PNG, file_argument="document", make_default=True)
    assert await standing() == {
        "e2e_convert_to_text": False,
        "e2e_convert_counted": False,
        "e2e_convert_with_query": True,
    }

    assert (await set_default(api, FOR_EVERYONE, "e2e_convert_counted", PNG))["is_default"] is True
    assert await standing() == {
        "e2e_convert_to_text": False,
        "e2e_convert_counted": True,
        "e2e_convert_with_query": False,
    }

    await remove(api, FOR_EVERYONE, "e2e_convert_counted", PNG)
    assert await standing() == {"e2e_convert_to_text": True, "e2e_convert_with_query": False}

    await remove(api, FOR_EVERYONE, "e2e_convert_with_query", PNG)
    await remove(api, FOR_EVERYONE, "e2e_convert_to_text", PNG)
    assert await standing() == {}
    assert await remove(api, FOR_EVERYONE, "e2e_convert_to_text", PNG, expect=404) == {
        "error": "e2e_convert_to_text is not declared for PNG image to Text for everyone"
    }


@pytest.mark.parametrize(
    ("tool", "to_format", "members", "error", "field"),
    [
        (
            "e2e_convert_with_query",
            TEXT,
            {},
            "Name which of document, query gets the file.",
            "file_argument",
        ),
        (
            "e2e_convert_with_query",
            TEXT,
            {"file_argument": "text"},
            "e2e_convert_with_query has no string input named text.",
            "file_argument",
        ),
        (
            "e2e_record",
            TEXT,
            {"file_argument": "value"},
            "e2e_record also requires key, and it is given only the file.",
            "tool",
        ),
        (
            "e2e_convert_to_text",
            PNG,
            {},
            "e2e_convert_to_text does not give PNG image: it states a result that is not a file.",
            "tool",
        ),
    ],
    ids=["several-inputs", "no-such-input", "a-further-input", "another-output"],
)
async def test_a_tool_that_does_not_fit_is_refused_in_one_sentence(
    bridge_stack: tuple[TaiStack, str], tool: str, to_format: str, members: dict[str, Any], error: str, field: str
) -> None:
    api = bridge_stack[0].api()
    for conversions in (FOR_EVERYONE, OWN):
        refused = await declare(api, conversions, tool, JPEG, to_format, expect=400, **members)
        assert refused == {"error": error, "field": field}
    assert await defaults_by_tool(api, JPEG, to_format, owner=None) == {}


async def test_a_private_preset_is_everyones_converter_only_once_shared_with_everyone(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _ = bridge_stack
    _, admin = await signed_in_member(stack, stack.api(), uniq, role="admin")
    preset = uniq("converter")
    await create_converting_preset(admin, preset)

    assert await declare(admin, FOR_EVERYONE, preset, "image/webp", expect=400) == {
        "error": f"Share {preset} with everyone first: this conversion is for everyone.",
        "field": "tool",
    }

    await share_with_everyone(admin, preset)
    declared = await declare(admin, FOR_EVERYONE, preset, "image/webp")
    assert (declared["owner"], declared["tool"], declared["file_argument"]) == (None, preset, "source")
    assert await defaults_by_tool(admin, "image/webp", owner=None) == {preset: True}


async def test_an_editor_reads_the_conversions_for_everyone_and_changes_none(
    bridge_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _ = bridge_stack
    _, editor = await signed_in_member(stack, stack.api(), uniq)
    before = await listed(stack.api(), owner=None)
    assert [(row["from_format"], row["tool"]) for row in await listed(editor, owner=None)] == [
        (row["from_format"], row["tool"]) for row in before
    ]

    await declare(editor, FOR_EVERYONE, "e2e_convert_to_text", PDF, expect=403)
    await set_default(editor, FOR_EVERYONE, "document_link_to_text", PDF, expect=403)
    await remove(editor, FOR_EVERYONE, "document_link_to_text", PDF, expect=403)
    assert await listed(stack.api(), owner=None) == before


@pytest.mark.needs("cli")
async def test_the_commands_read_and_change_both_lists(bridge_stack: tuple[TaiStack, str], tmp_path: Path) -> None:
    stack, root_token = bridge_stack
    server = (stack.origin(stack.port_a), root_token, tmp_path)
    pair = ("image/gif", TEXT)

    def printed(*args: str) -> list[dict[str, str]]:
        return table_rows(cli_text(run_tai(*server, "media-formats", *args, json_flag=False)))

    def of_the_pair() -> list[tuple[str, str, str]]:
        rows = printed("conversions")
        return [(row["OWNER"], row["TOOL"], row["DEFAULT"]) for row in rows if (row["FROM"], row["TO"]) == pair]

    assert {"FORMAT": PDF, "LABEL": "PDF", "KIND": "document"} in printed("list")

    (declared,) = printed("declare", "e2e_convert_to_text", *pair, "--for-everyone")
    assert declared == {
        "OWNER": "everyone",
        "FROM": pair[0],
        "TO": pair[1],
        "TOOL": "e2e_convert_to_text",
        "FILE ARGUMENT": "source",
        "DEFAULT": "true",
        "LOADED": "true",
    }
    printed(
        "declare", "e2e_convert_with_query", *pair, "--file-argument", "document", "--make-default", "--for-everyone"
    )
    assert of_the_pair() == [
        ("everyone", "e2e_convert_to_text", "false"),
        ("everyone", "e2e_convert_with_query", "true"),
    ]
    printed("set-default", *pair, "e2e_convert_to_text", "--for-everyone")
    cli_text(run_tai(*server, "media-formats", "remove", *pair, "e2e_convert_with_query", "--for-everyone"))

    (own,) = printed("declare", "e2e_convert_counted", *pair)
    assert own["OWNER"] not in ("", "everyone")
    assert of_the_pair() == [
        ("everyone", "e2e_convert_to_text", "true"),
        (own["OWNER"], "e2e_convert_counted", "true"),
    ]

    again = run_tai(*server, "media-formats", "declare", "e2e_convert_counted", *pair)
    assert cli_refusal(again, 409) == "e2e_convert_counted is already declared for GIF image to Text in your own list"

    cli_text(run_tai(*server, "media-formats", "remove", *pair, "e2e_convert_counted"))
    cli_text(run_tai(*server, "media-formats", "remove", *pair, "e2e_convert_to_text", "--for-everyone"))
    assert of_the_pair() == []

    assert isinstance(cli_json(run_tai(*server, "media-formats", "places"))["items"], list)
    set_lines = ("places", "set", "e2e-no-such-kind", "a-place", "--convert", ":".join(pair))
    unknown = run_tai(*server, "media-formats", *set_lines)
    assert cli_refusal(unknown, 404) == "kind e2e-no-such-kind is not a kind of place that converts files"
