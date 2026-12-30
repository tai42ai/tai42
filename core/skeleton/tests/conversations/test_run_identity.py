"""The identity a run's send into its conversation goes from: the turn it runs in, or where its late reply goes."""

from __future__ import annotations

import time

import pytest
from tai42_contract.channels import ChannelAddress, ChannelAddressError
from tai42_contract.conversations import TargetConversationConfig

from tai42_skeleton.conversations.run_identity import ConversationSender, conversation_sender_identity
from tai42_skeleton.conversations.thread_ids import person_thread_id

from .._fakes.addressing_channels import AddressingChannel
from .conftest import LuaEnv, _channel_route, _intake_record, create_record, person_address, standing_person
from .run_contexts import conversation_run, conversation_turn

_IDENTITY = "+15550001111"
_LEAD, _NEWEST = "+15550002222", "+15550003333"
_THREAD = person_thread_id("p-1")


class _SpelledChannel(AddressingChannel):
    """A channel whose participants are their digits, whatever a caller typed; it refuses ``refused``."""

    refused: str | None = None

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        assert recipient is not None
        if recipient == self.refused:
            raise ChannelAddressError("connection c-1 is not yours")
        digits = "".join(ch for ch in recipient if ch.isdigit())
        return ChannelAddress(our_identity=sender_identity or self.default_identity, address=f"+{digits}")


@pytest.fixture(autouse=True)
def channel(register_channel) -> _SpelledChannel:
    return register_channel("twilio", _SpelledChannel())


@pytest.fixture(autouse=True)
async def linked_thread(lua_env: LuaEnv) -> None:
    """A linked person's thread: the message ``lead`` from ``_LEAD``, then ``newest`` from ``_NEWEST``."""
    await lua_env.manager.put_route(_channel_route())
    await lua_env.manager.target_configs.upsert(
        TargetConversationConfig(target_kind="agent", target_name="echo", multichannel=True)
    )
    addresses = [person_address(_LEAD), person_address(_NEWEST)]
    person = standing_person("p-1", "line", target_name="echo").model_copy(update={"addresses": addresses})
    await lua_env.seed_person(person)
    now = time.time()
    for message_id, address, created_at in (("lead", _LEAD, now - 10), ("newest", _NEWEST, now)):
        record = _intake_record(message_id, f"in-{message_id}").model_copy(
            update={
                "thread_id": _THREAD,
                "client_address": address,
                "created_at": created_at,
                "updated_at": created_at,
            }
        )
        await create_record(lua_env.store, record, route=_channel_route(), intake_token=f"tok-{message_id}")


async def test_a_run_in_its_turn_answers_the_address_of_the_turn_s_message():
    with conversation_turn(_THREAD, _LEAD, "lead"):
        assert await conversation_sender_identity("twilio", _LEAD) == ConversationSender("line", _IDENTITY)
        assert await conversation_sender_identity("twilio", _NEWEST) is None


async def test_a_resumed_run_out_of_any_turn_answers_where_its_late_reply_goes():
    with conversation_run(_THREAD, _LEAD):
        assert await conversation_sender_identity("twilio", _NEWEST) == ConversationSender("line", _IDENTITY)
        assert await conversation_sender_identity("twilio", _LEAD) is None


async def test_a_turn_whose_own_record_is_gone_raises():
    with conversation_turn(_THREAD, _LEAD, "gone"), pytest.raises(RuntimeError, match="'gone'"):
        await conversation_sender_identity("twilio", _LEAD)


async def test_a_turn_whose_route_is_gone_raises(lua_env):
    await lua_env.redis.delete(lua_env.store.settings.keyspace.route_key("line"))

    with conversation_turn(_THREAD, _LEAD, "lead"), pytest.raises(RuntimeError, match="route 'line'"):
        await conversation_sender_identity("twilio", _LEAD)


async def test_a_recipient_typed_another_way_is_still_the_conversation_s_own():
    with conversation_turn(_THREAD, _LEAD, "lead"):
        assert await conversation_sender_identity("twilio", "+1 (555) 000-2222") == ConversationSender(
            "line", _IDENTITY
        )


async def test_the_channel_s_refusal_to_resolve_the_recipient_stops_the_send(channel):
    channel.refused = _LEAD
    with (
        conversation_turn(_THREAD, _LEAD, "lead"),
        pytest.raises(ChannelAddressError, match=r"^connection c-1 is not yours$"),
    ):
        await conversation_sender_identity("twilio", _LEAD)
