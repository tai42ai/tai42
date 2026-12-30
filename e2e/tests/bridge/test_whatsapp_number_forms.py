"""A form is published under the messaging account of the number that sends it.

Meta holds a published Flow in one messaging account, so the numbers of an account send the form by the one Flow, made
and published with the token of the number that sent it first, and a number of another account has its own made. The
form goes out to the number its caller typed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.fresh_digits import as_typed, fresh_digits
from tai42_e2e.recorded_sends import wait_one_send

from ._bridge_support import BridgeHarness, new_whatsapp_number, post_whatsapp_text

pytestmark = [
    pytest.mark.needs(
        "kind:channels:whatsapp",
        "kind:identity",
        "kind:interactions",
        "probe-tools",
        "helper:whatsapp",
        "setting:conversations",
        "setting:router:notifications",
        "setting:seeded-access-control",
        "setting:tool:notify_user",
        "store:redis",
        "topology:replicas",
    ),
    pytest.mark.leg("mock", "whatsapp"),
]


async def _form_sent(
    bridge: BridgeHarness, uniq: Callable[[str], str], number: dict[str, str], schema: dict[str, Any], *, ask: bool
) -> str:
    """Have a run of a person's message to ``number`` send them ``schema``'s form, as a question where ``ask``; the
    Flow it was sent by."""
    person, runs_as = fresh_digits(13), uniq("form-exec")
    given = {"channel": "whatsapp", "recipient": as_typed(person), "schema": schema}
    start = {"marker": "", "answer_format": "form", **given} if ask else {"message": "", **given}
    words = next(iter(start))
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=uniq("form-route").replace("_", "-"),
        tool="e2e_tool_target_park" if ask else "notify_user",
        runs_as=runs_as,
        channel="whatsapp",
        our_identity=number["phone_number_id"],
        start_expr=f"{json.dumps(start)} + {{{words}: .message}}",
        reply_expr="null",
    )
    prompt = uniq("form-prompt")
    await post_whatsapp_text(
        bridge, prompt, phone_number_id=number["phone_number_id"], wa_id=person, port=bridge.stack.port_b
    )

    sent = await wait_one_send(bridge.fake_whatsapp, prompt)
    assert (sent["phone_number_id"], sent["token"]) == (number["phone_number_id"], number["access_token"])
    assert (sent["type"], sent["to"]) == ("interactive", as_typed(person))
    return str(sent["payload"]["interactive"]["action"]["parameters"]["flow_id"])


async def test_numbers_of_one_messaging_account_share_a_forms_flow_and_another_account_has_its_own(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    account, other_account = fresh_digits(15), fresh_digits(15)
    api = bridge.api()
    first, sibling, stranger = [
        (await new_whatsapp_number(api, uniq, waba_id=waba_id))[1] for waba_id in (account, account, other_account)
    ]
    # A form no other case sends, so none of its Flows is made yet.
    name = {"type": "string", "title": f"Name {fresh_digits(6)}"}
    schema = {"type": "object", "properties": {"name": name}, "required": ["name"]}

    flow = await _form_sent(bridge, uniq, first, schema, ask=False)
    assert await _form_sent(bridge, uniq, sibling, schema, ask=False) == flow
    others = await _form_sent(bridge, uniq, stranger, schema, ask=True)

    assert others != flow
    calls = bridge.fake_whatsapp.calls
    made = [(call.payload["waba_id"], call.credential) for call in calls.named("create_flow")]
    assert made == [(account, first["access_token"]), (other_account, stranger["access_token"])]
    published = [(call.payload["flow_id"], call.credential) for call in calls.named("publish_flow")]
    assert published == [(flow, first["access_token"]), (others, stranger["access_token"])]
