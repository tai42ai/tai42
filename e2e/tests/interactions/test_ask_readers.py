"""Who reads an ask of a run that is no session: one rule on the pending list and the answer door.

A restricted key reads the asks whose ``key`` it is; a caller reads an ask addressed to its own
principal; an administrator reads an unaddressed ask and one addressed to a service principal, and
nobody else reads an ask — an administrator a member's ask included."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest

from tai42_e2e.keys import create_service_owner, mint_admin_key, mint_key_for, provision_operator, provision_owner
from tai42_e2e.pending_asks import ask_as, find_pending, visible_pending
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control")

_ADDRESSED_TO_ADMINISTRATORS = "interaction is addressed to the administrators"
_ADDRESSED_TO_ANOTHER_IDENTITY = "interaction is addressed to another identity"


async def _absent(stack: TaiStack, token: str, question: str) -> bool:
    items = await visible_pending(stack, stack.port_a, token)
    return all(question not in json.dumps(item) for item in items)


async def _answer(stack: TaiStack, token: str, interaction_id: str, answer: str) -> tuple[int, str]:
    api = stack.api(port=stack.port_a).with_token(token)
    resp = await api.request_raw("POST", f"/api/interactions/{interaction_id}/answer", json={"answer": answer})
    return resp.status_code, resp.text


async def test_a_service_principal_s_key_s_ask_is_read_by_the_key_and_the_administrators(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    service_id = await create_service_owner(root, uniq)
    _key_id, key_raw = await mint_key_for(root, uniq, service_id)
    administrator = await provision_operator(owned_keys_stack, root, uniq)
    _member_id, member = await provision_owner(owned_keys_stack, root, uniq)
    question = uniq("service-ask")

    asking = asyncio.create_task(ask_as(owned_keys_stack, key_raw, question))
    try:
        seen = await find_pending(owned_keys_stack, owned_keys_stack.port_a, administrator, question)
        assert seen["audience"] == service_id
        assert (await find_pending(owned_keys_stack, owned_keys_stack.port_a, key_raw, question))["interaction_id"] == (
            seen["interaction_id"]
        )
        assert await _absent(owned_keys_stack, member, question)
        status, text = await _answer(owned_keys_stack, member, seen["interaction_id"], "no")
        assert (status, _ADDRESSED_TO_ANOTHER_IDENTITY in text) == (403, True), text

        status, text = await _answer(owned_keys_stack, administrator, seen["interaction_id"], "from-an-administrator")
        assert status == 200, text
        assert "from-an-administrator" in json.dumps(await asyncio.wait_for(asking, timeout=10.0))
    finally:
        if not asking.done():
            asking.cancel()


async def test_an_administrator_s_ask_naming_a_service_principal_keeps_it_and_reaches_the_administrators(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    service_id = await create_service_owner(root, uniq)
    _service_key_id, service_key = await mint_key_for(root, uniq, service_id)
    _admin_key_id, admin_key = await mint_admin_key(root, uniq)
    administrator = await provision_operator(owned_keys_stack, root, uniq)
    question = uniq("named-service")

    asking = asyncio.create_task(ask_as(owned_keys_stack, admin_key, question, audience=service_id))
    try:
        seen = await find_pending(owned_keys_stack, owned_keys_stack.port_a, administrator, question)
        assert seen["audience"] == service_id
        # A restricted key reads the asks whose key it is: this one an administrator's key raised.
        assert await _absent(owned_keys_stack, service_key, question)
        status, text = await _answer(owned_keys_stack, administrator, seen["interaction_id"], "answered")
        assert status == 200, text
        assert "answered" in json.dumps(await asyncio.wait_for(asking, timeout=10.0))
    finally:
        if not asking.done():
            asking.cancel()


async def test_an_administrator_s_ask_naming_a_member_is_the_member_s_alone(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    member_id, member = await provision_owner(owned_keys_stack, root, uniq)
    _admin_key_id, admin_key = await mint_admin_key(root, uniq)
    administrator = await provision_operator(owned_keys_stack, root, uniq)
    question = uniq("named-member")

    asking = asyncio.create_task(ask_as(owned_keys_stack, admin_key, question, audience=member_id))
    try:
        seen = await find_pending(owned_keys_stack, owned_keys_stack.port_a, member, question)
        assert seen["audience"] == member_id
        assert await _absent(owned_keys_stack, administrator, question)
        status, text = await _answer(owned_keys_stack, administrator, seen["interaction_id"], "no")
        assert (status, _ADDRESSED_TO_ANOTHER_IDENTITY in text) == (403, True), text

        status, text = await _answer(owned_keys_stack, member, seen["interaction_id"], "from-the-member")
        assert status == 200, text
        assert "from-the-member" in json.dumps(await asyncio.wait_for(asking, timeout=10.0))
    finally:
        if not asking.done():
            asking.cancel()


async def test_an_unaddressed_ask_is_the_administrators(owned_keys_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    _member_id, member = await provision_owner(owned_keys_stack, root, uniq)
    _admin_key_id, admin_key = await mint_admin_key(root, uniq)
    administrator = await provision_operator(owned_keys_stack, root, uniq)
    question = uniq("unaddressed")

    asking = asyncio.create_task(ask_as(owned_keys_stack, admin_key, question))
    try:
        seen = await find_pending(owned_keys_stack, owned_keys_stack.port_a, administrator, question)
        assert seen.get("audience") is None
        assert await _absent(owned_keys_stack, member, question)
        status, text = await _answer(owned_keys_stack, member, seen["interaction_id"], "no")
        assert (status, _ADDRESSED_TO_ADMINISTRATORS in text) == (403, True), text

        status, text = await _answer(owned_keys_stack, administrator, seen["interaction_id"], "from-another-admin")
        assert status == 200, text
        assert "from-another-admin" in json.dumps(await asyncio.wait_for(asking, timeout=10.0))
    finally:
        if not asking.done():
            asking.cancel()
