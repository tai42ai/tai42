"""The notifications feed per principal for a note a session turn writes, as for one a key writes.

Over ``ownership_stack`` (access control on, the sessions family, a member of two principals in the neutral accounts
provider), a session's turn calls ``notify_user`` through the bridge, bound as the session's opener:

- a member's turn with no ``audience`` addresses their principal: read by them, by no administrator and no other
  member;
- an administrator's turn with no ``audience`` lands deployment-wide: read by every administrator, by no member;
- a member's turn naming their own person's second principal lands there, and one naming another person's principal
  is refused ``403`` with the one text.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.notifications_feed import identity_feed
from tai42_e2e.session_log import final_text
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack

from ._ownership_support import notifications_with_message, sign_in_person, two_principals_of_a_member

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:interactions",
    "kind:accounts",
    "kind:versioning",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
)

_OUTSIDE_PERSON = "a write may address only a principal of the writer's own person"


async def _turn_notifies(api: ApiClient, uniq: Callable[[str], str], arguments: dict[str, Any]) -> dict[str, Any]:
    """One turn of a session ``api``'s caller opens calling ``notify_user`` with ``arguments``: the bridge's answer."""
    script = {"call_tool": "notify_user", "call_arguments": arguments}
    session = await opened(api, await template(api, uniq, tools=["notify_user"], kind_settings=script))
    await api.post(f"/api/sessions/{session}/input", json={"text": "notify"})
    await state(api, session, "idle")
    answered = json.loads(await final_text(api, session, 1))
    await close(api, session)
    return answered


async def test_a_member_s_turn_with_no_audience_addresses_their_principal(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    member = await sign_in_person(stack, uniq, role="editor")
    other = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    message = uniq("member-turn-note")

    answered = await _turn_notifies(member.account, uniq, {"message": message})

    assert answered["ok"] is True, answered
    (record,) = await notifications_with_message(member.account, message)
    assert (record["audience"], record["owner"], record["key"]) == (member.principal, member.principal, None)
    for outsider in (admin.account, admin.key, other.account, other.key):
        assert await notifications_with_message(outsider, message) == []


async def test_an_administrator_s_turn_with_no_audience_lands_deployment_wide(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    other_admin = await sign_in_person(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    message = uniq("admin-turn-note")

    answered = await _turn_notifies(admin.account, uniq, {"message": message})

    assert answered["ok"] is True, answered
    for administrator in (admin.account, other_admin.account, other_admin.key):
        (record,) = await notifications_with_message(administrator, message)
        assert record["audience"] is None, record
    for outsider in (member.account, member.key):
        assert await notifications_with_message(outsider, message) == []


async def test_a_member_s_turn_lands_on_their_person_s_other_principal_and_is_refused_another_person_s(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    first, second = two_principals_of_a_member()
    first_key = root.with_token((await mint_key_for(root, uniq, first, scopes=["*"]))[1])
    outsider = await sign_in_person(stack, uniq, role="editor")
    landing, refused = uniq("to-second"), uniq("to-outsider")

    answered = await _turn_notifies(first_key, uniq, {"message": landing, "audience": second})
    assert answered["ok"] is True, answered
    (record,) = [note for note in identity_feed(stack, second) if note["message"] == landing]
    assert record["audience"] == second, record

    answered = await _turn_notifies(first_key, uniq, {"message": refused, "audience": outsider.principal})
    assert answered["ok"] is False, answered
    assert _OUTSIDE_PERSON in answered["error"], answered
    assert await notifications_with_message(outsider.account, refused) == []
