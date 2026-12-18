"""Receipt-race: a delivery receipt that lands while the send record is still pending_delivery.

The platform publishes the outbound reverse index per chunk (so a receipt can resolve to the
record) BEFORE the send loop reaches ``mark_provisional``. A receipt arriving in that window
resolves to a record still in ``pending_delivery``; the skeleton seam PARKS it (stages the
terminal target on ``pending_receipt`` and returns without raising) so the door acks, and the
completing ``mark_provisional`` applies the parked receipt straight to the terminal. This drives
that exact ordering end to end.

The ordering is made deterministic by a mid-send barrier on the twilio stub: the answer is long
enough to split into more than one SMS chunk, and the stub holds the SECOND chunk's send open
while the test posts the vendor status callback for the FIRST chunk's already-indexed
``MessageSid``. That guarantees the callback lands while the record is still ``pending_delivery``
(the first chunk is indexed, ``mark_provisional`` has not run). The stub's automatic receipt for
the first chunk is withheld, so the second chunk goes out only once the platform's receipt wait
elapses, and the test's own callback is the first chunk's only receipt. While the send is held, the
record is read back through the route owner's transcript to prove the receipt is parked
(``delivery_status`` still ``pending_delivery``, ``pending_receipt`` set); once the send
completes the record is terminal ``delivered`` with the answer intact and every chunk sent
exactly once.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.manifests import BRIDGE_TWILIO_CLIENT, BRIDGE_TWILIO_FROM
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.waiting import wait_for_async

from ._bridge_support import (
    TWILIO_INBOUND_PATH,
    TWILIO_STATUS_PATH,
    BridgeHarness,
    post_inbound,
    transcript_path,
    wait_channel_send_count,
)

# FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL. The reproduction leans
# on the twilio stub's mid-send barrier: without a controllable hold on the send the sub-millisecond
# pending_delivery window cannot be hit deterministically.
pytestmark = [
    pytest.mark.needs(
        "kind:channels:twilio",
        "kind:identity",
        "helper:twilio",
        "setting:agent-kind:e2e-fake-kind",
        "setting:conversations",
        "setting:seeded-access-control",
    ),
    pytest.mark.skipif(
        HarnessSettings().is_real("twilio"),
        reason="FakeTwilio is the 'twilio' mock leg; the real leg runs under TAI_E2E_REAL",
    ),
]

# Long enough to split into more than one twilio SMS chunk (max_message_chars['twilio'] == 1600),
# with the marker in every chunk so a send count matches on any chunk and the transcript answer
# is found by substring.
_LONG_ANSWER_TOKENS = 500


def _long_answer(marker: str) -> str:
    return " ".join(f"{marker}-{index:04d}" for index in range(_LONG_ANSWER_TOKENS))


async def _answer_record(bridge: BridgeHarness, route_name: str, marker: str) -> dict | None:
    """The route owner's transcript item for the answer carrying ``marker`` under ``route_name``,
    or ``None`` while none is written yet. The whole record, so it carries ``delivery_status`` and
    ``pending_receipt``."""
    listing = await bridge.api().get(f"/api/conversations/{route_name}/threads")
    for thread in listing["items"]:
        transcript = await bridge.api().get(transcript_path(route_name, thread["thread_id"]))
        for item in transcript["items"]:
            if marker in (item.get("answer") or ""):
                return item
    return None


async def test_receipt_before_provisional_is_parked_and_applied(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    identity = BRIDGE_TWILIO_FROM
    client = BRIDGE_TWILIO_CLIENT
    exec_key = uniq("rr-exec")
    # The turn answers its input back verbatim, so the answer is the long text the inbound carries.
    agent = await bridge.session_target(exec_key, kind_settings={"reply_prefix": ""})
    route_name = uniq("rr-route").replace("_", "-")
    await bridge.create_channel_route(
        route_name=route_name, agent=agent, runs_as=exec_key, channel="twilio", our_identity=identity
    )
    port = bridge.stack.port_b

    marker = uniq("rr-ans")
    answer = _long_answer(marker)

    # The barrier fires after each recorded send; on the second chunk it posts the delivered
    # status for the first chunk's already-indexed sid (the record is still pending_delivery),
    # then snapshots the record through the owner's transcript to prove the park. Failures are
    # captured and re-raised in the test so a barrier fault never hides behind a delivery 5xx.
    parked: list[dict] = []
    ack_codes: list[int] = []
    errors: list[BaseException] = []

    async def barrier() -> None:
        # Act once, when the answer's SECOND chunk has just been recorded: the first chunk's sid
        # is already published in the reverse index, the send has not reached mark_provisional, so
        # the record is still pending_delivery. Holding this chunk's send open keeps it there
        # while the receipt for the first chunk is posted and the parked record is read back.
        chunks = bridge.fake_twilio.sends_matching(marker)
        if len(chunks) != 2 or parked or errors:
            return
        try:
            status = bridge.twilio_status(message_sid=chunks[0]["sid"], status="delivered", port=port)
            resp = await post_inbound(bridge.stack, TWILIO_STATUS_PATH, status, port=port)
            ack_codes.append(resp.status_code)
            snapshot = await wait_for_async(
                lambda: _answer_record(bridge, route_name, marker),
                deadline=10.0,
                message="answer record never appeared in the transcript while the send was held",
            )
            parked.append(snapshot)
        except BaseException as exc:
            errors.append(exc)

    bridge.fake_twilio.receipts.withhold(f"{marker}-0000")
    bridge.fake_twilio.send_barrier = barrier
    try:
        inbound = bridge.twilio_inbound(our_identity=identity, client=client, text=answer, port=port)
        assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204

        # Wait for the held send to capture the parked snapshot (or report a barrier fault). The
        # barrier runs in the stub's own loop, so the test must not race past it.
        async def _barrier_done() -> bool:
            return bool(parked or errors)

        await wait_for_async(
            _barrier_done, deadline=45.0, message="the mid-send barrier never posted the early receipt"
        )
    finally:
        bridge.fake_twilio.send_barrier = None

    if errors:
        raise errors[0]

    assert len(bridge.fake_twilio.sends_matching(marker)) >= 2, (
        "the answer must split into at least two chunks to hold the race window open"
    )

    # The receipt door acked the early receipt (no 5xx / redelivery storm).
    assert ack_codes == [204], f"expected the held-send receipt to ack 204, saw {ack_codes!r}"

    # The receipt was parked while the record was still pending_delivery: the owner's whole
    # record carries pending_receipt staged to the terminal target.
    (snapshot,) = parked
    assert snapshot["delivery_status"] == "pending_delivery", snapshot
    assert snapshot["pending_receipt"] == "delivered", snapshot
    message_id = snapshot["message_id"]

    # Once the send completes, mark_provisional applies the parked receipt straight to delivered.
    async def _terminal() -> dict | None:
        record = await bridge.get_record(route_name, message_id)
        return record if record["delivery_status"] == "delivered" else None

    final = await wait_for_async(
        _terminal, deadline=20.0, message=f"record {message_id} never settled delivered after the send completed"
    )
    assert final["answer"] == answer, "the answer must survive the receipt race intact"
    assert final.get("pending_receipt") is None, "the parked receipt is cleared once applied"

    # The parked receipt corresponds to already-ledgered chunks: every chunk was sent exactly
    # once, the recorded parts' provider ids account for each, and nothing is re-sent after the
    # record delivered.
    sent = bridge.fake_twilio.sends_matching(marker)
    sent_count = len(sent)
    ledgered = [provider_id for part in final["sends"] for provider_id in part["provider_message_ids"]]
    assert ledgered == [send["sid"] for send in sent], f"{sent_count} sends but ledgered ids {ledgered!r}"
    stable = await wait_channel_send_count(bridge.fake_twilio, marker, sent_count, deadline=5.0)
    assert len(stable) == sent_count, "a chunk was re-sent after the record was delivered"

    # The caller projection withholds the delivery bookkeeping: pending_receipt is the route
    # owner's alone. A principal the route is shared with reads the transcript as the
    # caller_view, which never carries the field.
    sharee = await create_service_owner(bridge.api(), uniq, role="admin")
    _sharee_key, sharee_token = await mint_key_for(bridge.api(), uniq, sharee, scopes=["e2e-all"])
    await bridge.api().post(f"/api/conversations/{route_name}/share", json={"with": [sharee]})
    scoped = bridge.api(token=sharee_token)
    thread_id = snapshot["thread_id"]
    caller_transcript = await scoped.get(transcript_path(route_name, thread_id))
    caller_items = [item for item in caller_transcript["items"] if marker in (item.get("answer") or "")]
    assert caller_items, caller_transcript
    assert all("pending_receipt" not in item for item in caller_items), caller_items
