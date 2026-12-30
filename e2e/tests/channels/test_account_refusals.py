"""A connection its service refuses is written ``error`` with the service's words, and its owner is told once.

The refusal is found at a send, by an event at the door or by the probe, whichever process finds it. From then on the
account is served nowhere: the door ends its posts, its route tells why and the probe passes it over. A reconnect that
works serves it again. An event of another kind, a send refused for its recipient and a probe the service does not
answer change nothing. The probe reads each served connection once an interval, however many workers run it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest

from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.connections import connect_shared, connection_view, reconnect, told_out_of_use
from tai42_e2e.manifests import CHANNELS_PROBE_INTERVAL_SECONDS
from tai42_e2e.notifications_feed import messages_naming, noted
from tai42_e2e.probe_records import decoded_records, wait_decoded_records
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.account_channel import AccountPost
from tai42_e2e_fixtures.line_steps import (
    OUT_OF_USE_TEXT,
    PROBE_STANDS,
    PROBE_UNREACHABLE,
    REFUSED_RECIPIENT_MARK,
    REFUSED_SEND_MARK,
    SEND_REFUSAL,
    line_identity,
    probe_answer_key,
    probe_read_key,
)
from tai42_e2e_kinds.names import LINE_CHANNEL, LINE_CONNECTOR, LINE_FIELD, LINE_WAY

from ._account_support import (
    ACCOUNT_DEADLINE,
    Holder,
    connect_line,
    echo_route,
    holder,
    line_message,
    put_out_of_use,
    record_value,
    sends_to,
    slug,
    wait_failed_reply,
    wait_sends_to,
)

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:channels:e2e-line-channel",
        "kind:connectors",
        "kind:accounts",
        "kind:interactions",
        "mutable",
        "probe-tools",
        "store:redis",
        "topology:replicas",
        "setting:conversations:redis",
        "setting:manifest:connectors=e2e_line",
        "setting:seeded-access-control",
    ),
]

#: What the probe is answered of a line whose key the service takes no more.
_PROBE_REFUSAL = "the service answered the probe: this key was withdrawn"


@dataclass(frozen=True)
class _Line:
    """A routed line of a person's: its key, its connection, its route, and a participant of it."""

    owner: Holder
    line_key: str
    connection_id: str
    route: str
    sender: str

    @property
    def account(self) -> str:
        return line_identity(self.line_key)

    def message(self, uniq: Callable[[str], str], text: str) -> AccountPost:
        return line_message(uniq, self.line_key, self.sender, text)


async def _routed_line(stack: TaiStack, uniq: Callable[[str], str]) -> _Line:
    person = await holder(stack, uniq)
    line_key, route = uniq("line-key"), slug(uniq, "account-route")
    connection_id = (await connect_line(person.api, line_key))["connection_id"]
    await echo_route(person, route, LINE_CHANNEL, connection_id)
    return _Line(person, line_key, connection_id, route, uniq("sender"))


async def _answer_the_probe(stack: TaiStack, account: str, answer: str) -> None:
    """Have the probe read ``answer`` of the line ``account`` from its next read on."""
    await record_value(stack, probe_answer_key(account), answer)


async def _by_a_send(stack: TaiStack, uniq: Callable[[str], str], line: _Line) -> None:
    refused = line.message(uniq, f"hello {REFUSED_SEND_MARK}")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, refused)).ended == "accepted"
    assert (await wait_failed_reply(line.owner.api, line.route))["delivery_status"] == "failed"


async def _by_an_event(stack: TaiStack, uniq: Callable[[str], str], line: _Line) -> None:
    await put_out_of_use(stack, uniq, line.account)


async def _by_the_probe(stack: TaiStack, uniq: Callable[[str], str], line: _Line) -> None:
    await _answer_the_probe(stack, line.account, _PROBE_REFUSAL)


@pytest.mark.parametrize(
    ("refuse", "text"),
    [(_by_a_send, SEND_REFUSAL), (_by_an_event, OUT_OF_USE_TEXT), (_by_the_probe, _PROBE_REFUSAL)],
    ids=["send", "event", "probe"],
)
async def test_a_refused_line_is_written_error_told_to_its_owner_once_and_served_again_by_a_reconnect(
    channel_accounts_stack: TaiStack,
    uniq: Callable[[str], str],
    refuse: Callable[[TaiStack, Callable[[str], str], _Line], Awaitable[None]],
    text: str,
) -> None:
    stack = channel_accounts_stack
    line = await _routed_line(stack, uniq)

    await refuse(stack, uniq, line)

    owner_on_b = line.owner.on(stack, stack.port_b)
    await told_out_of_use(owner_on_b, line.connection_id, text, deadline=ACCOUNT_DEADLINE)
    route = await owner_on_b.get(f"/api/conversations/{line.route}")
    assert route["connection"]["refusal"] == f"your line for {LINE_CHANNEL}: {text}"
    message = line.message(uniq, "are you there")
    for port in (stack.port_a, stack.port_b):
        assert (await taken_at_door(stack, port, LINE_CHANNEL, message)).ended == "no_connection"
    assert sends_to(stack, LINE_CHANNEL, line.sender) == []

    # The probe goes on reading the line once it is served again: its next answer is the key stands.
    await _answer_the_probe(stack, line.account, PROBE_STANDS)
    remade = await reconnect(line.owner.api, line.connection_id, {LINE_FIELD: line.line_key})

    assert (remade["connection_id"], remade["state"], remade["state_text"]) == (line.connection_id, "connected", None)
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, message)).ended == "accepted"
    (reply,) = await wait_sends_to(stack, LINE_CHANNEL, line.sender)
    assert (reply["text"], reply["connection_id"]) == (message.text, line.connection_id)
    assert await messages_naming(line.owner.api, line.account) == [f"{LINE_CHANNEL} · {line.account}: {text}"]


async def test_a_refused_shared_line_is_told_to_its_owner_and_not_to_who_routes_it(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    admin, person = await holder(stack, uniq, role="admin"), await holder(stack, uniq)
    line_key, name = uniq("line-key"), slug(uniq, "account-route")
    account = line_identity(line_key)
    connection_id = await connect_shared(admin.api, LINE_CONNECTOR, LINE_WAY, {LINE_FIELD: line_key})
    try:
        await echo_route(person, name, LINE_CHANNEL, connection_id)

        await put_out_of_use(stack, uniq, account, port=stack.port_b)

        await noted(admin.api, account, deadline=ACCOUNT_DEADLINE)
        assert await messages_naming(person.api, account) == []
        route = await person.api.get(f"/api/conversations/{name}")
        assert route["connection"]["refusal"] == f"the shared line for {LINE_CHANNEL}: {OUT_OF_USE_TEXT}"
    finally:
        await admin.api.delete(f"/api/connections/{connection_id}")


async def test_another_event_a_refused_recipient_and_a_probe_with_no_answer_leave_the_line_as_it_is(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    line = await _routed_line(stack, uniq)

    event = AccountPost(account=line.account, message_id=uniq("message"), event="line_renamed")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, event)).ended == "event"
    unreached = line.message(uniq, f"hello {REFUSED_RECIPIENT_MARK}")
    assert (await taken_at_door(stack, stack.port_a, LINE_CHANNEL, unreached)).ended == "accepted"
    assert (await wait_failed_reply(line.owner.api, line.route))["delivery_status"] == "failed"
    await _answer_the_probe(stack, line.account, PROBE_UNREACHABLE)
    # A read recorded from here on is answered so, and has ended once the one after it is recorded.
    read = probe_read_key(line.account)
    seen = len(decoded_records(stack, read))
    await wait_decoded_records(stack, read, count=seen + 2, deadline=ACCOUNT_DEADLINE)

    view = await connection_view(line.owner.api, line.connection_id)
    assert (view["state"], view["state_text"]) == ("connected", None)
    message = line.message(uniq, "still here")
    assert (await taken_at_door(stack, stack.port_b, LINE_CHANNEL, message)).ended == "accepted"
    # The refused reply's sender is told of it by a notice, which goes out beside the echo.
    sent = await wait_sends_to(stack, LINE_CHANNEL, line.sender, count=2)
    assert sorted(send["text"] for send in sent) == sorted([ERROR_ANSWER_TEXT, message.text])
    assert await messages_naming(line.owner.api, line.account) == []


async def test_the_probe_reads_each_served_line_once_an_interval_and_one_out_of_use_again_once_reconnected(
    channel_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = channel_accounts_stack
    person = await holder(stack, uniq)
    keys = [uniq("line-key"), uniq("line-key")]
    refused, _served = [(await connect_line(person.api, line_key))["connection_id"] for line_key in keys]
    refused_read, served_read = [probe_read_key(line_identity(line_key)) for line_key in keys]
    await wait_decoded_records(stack, refused_read, deadline=ACCOUNT_DEADLINE)

    async def two_more_served_reads() -> None:
        count = len(decoded_records(stack, served_read)) + 2
        await wait_decoded_records(stack, served_read, count=count, deadline=ACCOUNT_DEADLINE)

    await put_out_of_use(stack, uniq, line_identity(keys[0]))
    # A tick listed before the event has ended by the second read of the other line.
    await two_more_served_reads()
    seen = decoded_records(stack, refused_read)
    await two_more_served_reads()
    assert decoded_records(stack, refused_read) == seen

    times = [read["at"] for read in decoded_records(stack, served_read)]
    # Two workers ticking each on its own would read twice an interval.
    assert times[-1] - times[0] > (len(times) - 1) * CHANNELS_PROBE_INTERVAL_SECONDS * 0.75, times

    await reconnect(person.on(stack, stack.port_b), refused, {LINE_FIELD: keys[0]})
    await wait_decoded_records(stack, refused_read, count=len(seen) + 1, deadline=ACCOUNT_DEADLINE)
