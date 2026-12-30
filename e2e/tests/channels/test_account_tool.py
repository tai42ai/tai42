"""A tool item acting on a channel's account uses the channel's connector: a call is handed one of the caller's lines.

The one line a caller holds is handed over unnamed; of several the call names one, its own or a shared one. The tool
gets the line's credential and answers none of it. A line that may not be used refuses the call, in the words that say
what to do.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.connections import connect_shared
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text
from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.line_steps import (
    OUT_OF_USE_TEXT,
    line_identity,
    line_name,
    tool_credential_key,
)
from tai42_e2e_kinds.names import LINE_CHANNEL, LINE_CONNECTOR, LINE_DETAIL, LINE_FIELD, LINE_WAY

from ._account_support import Holder, connect_line, holder, put_out_of_use

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:channels:e2e-line-channel",
        "kind:connectors",
        "kind:accounts",
        "mutable",
        "store:redis",
        "topology:replicas",
        "setting:manifest:connectors=e2e_line",
        "setting:seeded-access-control",
    ),
]

#: The tool that answers which line its call was handed.
_TOOL = "e2e_line_account"


def _told(account: str) -> dict[str, Any]:
    """What the tool answers of the line ``account``."""
    return {"account_identity": account, "details": {LINE_DETAIL: line_name(account)}}


async def _refused(stack: TaiStack, caller: Holder, arguments: dict[str, Any]) -> str:
    return refusal_text(await call_as(stack, caller.token, _TOOL, arguments, port=stack.port_b))


async def test_a_call_is_handed_the_caller_s_one_line_and_tells_none_of_its_key(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key = uniq("line-key")
    account = line_identity(line_key)
    made = await connect_line(person.on(stack, stack.port_a), line_key)

    called = await call_as(stack, person.token, _TOOL, port=stack.port_b)

    assert answer_of(called) == _told(account)
    assert line_key not in json.dumps(called.structured_content)
    assert decoded_records(stack, tool_credential_key(account)) == [
        {"connection_id": made["connection_id"], "credential": fingerprint(line_key)}
    ]


async def test_of_several_lines_the_call_names_one_and_it_is_the_caller_s(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person, other = await holder(stack, uniq), await holder(stack, uniq)
    keys = [uniq("line-key"), uniq("line-key")]
    made = [await connect_line(person.api, line_key) for line_key in keys]
    foreign = await connect_line(other.api, uniq("line-key"))

    assert f"you hold 2 lines for {LINE_CHANNEL}: name one in connection" in await _refused(stack, person, {})

    for line_key, record in zip(keys, made, strict=True):
        named = await call_as(stack, person.token, _TOOL, {"connection": record["connection_id"]})
        assert answer_of(named) == _told(line_identity(line_key))
    refused = await _refused(stack, person, {"connection": foreign["connection_id"]})
    assert f"connection {foreign['connection_id']} is not yours" in refused
    assert decoded_records(stack, tool_credential_key(foreign["account_identity"])) == []


async def test_a_line_out_of_use_refuses_its_owner_s_call_with_the_cause(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    line_key = uniq("line-key")
    account = line_identity(line_key)
    await connect_line(person.api, line_key)
    await put_out_of_use(stack, uniq, account)

    assert f"your line for {LINE_CHANNEL}: {OUT_OF_USE_TEXT}" in await _refused(stack, person, {})

    assert decoded_records(stack, tool_credential_key(account)) == []


async def test_a_caller_with_no_line_is_told_to_connect_one_and_a_shared_line_serves_them(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, person = await holder(stack, uniq, role="admin"), await holder(stack, uniq)
    assert f"you have no line for {LINE_CHANNEL}: connect it" in await _refused(stack, person, {})

    line_key = uniq("line-key")
    account = line_identity(line_key)
    connection_id = await connect_shared(admin.api, LINE_CONNECTOR, LINE_WAY, {LINE_FIELD: line_key})
    # A line shared with everyone is one more line of every caller of the stack: it goes with the case.
    try:
        assert answer_of(await call_as(stack, person.token, _TOOL)) == _told(account)
        await put_out_of_use(stack, uniq, account)
        refused = await _refused(stack, person, {})
        assert f"the shared line for {LINE_CHANNEL}: {OUT_OF_USE_TEXT}" in refused
    finally:
        await admin.api.delete(f"/api/connections/{connection_id}")
