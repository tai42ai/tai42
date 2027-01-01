"""The authed API door: the sync-wait/callback split, the signed callback, and the caller identity model."""

from __future__ import annotations

import asyncio
import json

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import errors as errors_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import keys as keys_module

from .._fakes.conversation_operations import serve_operations_manager
from .conftest import (
    DeclaresNoRunKind,
    EchoTool,
    FakeChannel,
    FakeManager,
    MemoryTool,
    _accepting_callback,
    _all_record_ids,
    _api_route,
    _api_route_no_callback,
    _channel_route,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _wire,
    _wire_tool,
    echo,
    serve_tool,
)
from .pairing_harness import LINK_CODE_RE, seed_target_config
from .read_doors_harness import reading_as


class _SlowTool(DeclaresNoRunKind):
    """A tool registry whose tool echoes the message once ``release`` is set."""

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        await park_until(self._release)
        return f"echo: {arguments['message']}"


async def test_api_wait_fast_returns_answer_and_suppresses_callback(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()

    assert result.answer is not None
    assert result.answer.answer == "echo: hello"
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.caller_principal == "alice"
    assert record.delivery_status is DeliveryStatus.DELIVERED
    # The sync-wait delivered it, so NO callback was POSTed (no double-fire).
    assert posted == []


async def test_an_api_error_outcome_carries_the_route_reply_texts_error(conversations_env, monkeypatch):
    # An api-door error surfaces the route's ``reply_texts.error`` in the sync-wait
    # ConversationAnswer: the caller sees the custom reply, not the built-in default.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    _wire(monkeypatch, FakeManager(_tool_api_route(reply_texts=reply_texts_in("es", error=spanish), locale="es")))

    def _boom(kw):
        raise RuntimeError("tool blew up")

    _wire_tool(monkeypatch, _boom)

    async def _post(url, body, signature, timeout_seconds):
        return 200

    monkeypatch.setattr(delivery_api_module, "_post_callback", _post)

    result = await api_door_module.submit_api_message(
        "tool-api", "user-7", "hi", "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()

    assert result.answer is not None
    assert result.answer.status == "error"
    assert result.answer.answer == spanish
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert "tool blew up" in record.error


async def test_api_no_wait_returns_202_then_posts_signed_callback(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    posted: list = []

    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: (url, signature)),
    )

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=0, client_connected=_connected
    )
    assert result.answer is None  # 202
    await _settle()

    assert len(posted) == 1
    assert posted[0][0] == "https://cb.example/x"
    assert posted[0][1].startswith("sha256=")
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_api_slow_wait_returns_202_then_posts_the_callback(conversations_env, monkeypatch):
    # A turn that does NOT finish inside the wait window falls back to 202 and its answer
    # is delivered by exactly one callback — the timeout arm of the wait, then the
    # not-yet-done arm of _deliver_when_done, with no double-fire against the sweep.
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    release = asyncio.Event()

    serve_tool(monkeypatch, _SlowTool(release))
    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=1, client_connected=_connected
    )
    assert result.answer is None  # the wait elapsed before the turn finished: 202

    release.set()
    await _settle()

    assert posted == ["https://cb.example/x"]  # exactly one callback, no double-fire
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_the_sync_wait_ends_at_the_route_s_own_max(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool", sync_wait_max_seconds=1)))
    release = asyncio.Event()
    serve_tool(monkeypatch, _SlowTool(release))
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    async with asyncio.timeout(WAIT_TIMEOUT_S):
        result = await api_door_module.submit_api_message(
            "chat", "user-7", "hello", "alice", wait_seconds=99999, client_connected=_connected
        )

    assert result.answer is None
    release.set()
    await _settle()


async def test_api_no_callback_slow_wait_202_then_readable_by_poll_and_no_callback(conversations_env, monkeypatch):
    # A poll-only api route (no callback declared): a turn that outruns the wait falls back
    # to 202, its answer is served terminal-readable from the poll door, and NO callback is
    # ever attempted — the exact path a caller using only sync/poll takes.
    from tai42_skeleton.operations import conversations as ops_module

    route = _api_route_no_callback()
    _wire(monkeypatch, FakeManager(route))
    serve_operations_manager(monkeypatch, lambda: FakeManager(route))

    release = asyncio.Event()

    serve_tool(monkeypatch, _SlowTool(release))
    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=1, client_connected=_connected
    )
    assert result.answer is None  # the wait elapsed before the turn finished: 202

    release.set()
    await _settle()

    assert posted == []  # a poll-only route never POSTs a callback
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    # The consumer's seam: the poll door serves the poster, the principal its address names, the
    # answer back off the terminal record.
    with reading_as(monkeypatch, "alice"):
        view = await ops_module.get_conversation_message("chat", result.message_id)
    assert view["answer"] == "echo: hello"
    assert view["delivery_status"] == DeliveryStatus.DELIVERED.value


# -- the inline-200 precondition: a receiver still connected --------------------


async def _gone() -> bool:
    return False


async def test_api_wait_gone_client_falls_to_the_signed_callback(conversations_env, monkeypatch):
    # The turn finishes inside the window but the client has hung up (probe False): the inline
    # claim is NOT taken, so the response carries no inline answer and the answer is delivered
    # by exactly one signed callback — never a write to a closed socket.
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    posted: list = []

    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: (url, signature)),
    )

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_gone
    )
    assert result.answer is None  # no inline answer written to a gone client
    await _settle()

    assert len(posted) == 1  # delivered by exactly one signed callback
    assert posted[0][1].startswith("sha256=")
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_api_wait_gone_client_poll_only_is_terminal_readable_and_posts_nothing(conversations_env, monkeypatch):
    # A gone client on a poll-only route (no callback declared): the answer is not written inline
    # and no callback is POSTed; the record is driven terminal and served back off the poll door.
    from tai42_skeleton.operations import conversations as ops_module

    route = _api_route_no_callback()
    _wire(monkeypatch, FakeManager(route))
    serve_operations_manager(monkeypatch, lambda: FakeManager(route))
    _wire_tool(monkeypatch, echo)
    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_gone
    )
    assert result.answer is None
    await _settle()

    assert posted == []  # a poll-only route never POSTs a callback
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    with reading_as(monkeypatch, "alice"):
        view = await ops_module.get_conversation_message("chat", result.message_id)
    assert view["answer"] == "echo: hello"
    assert view["delivery_status"] == DeliveryStatus.DELIVERED.value


async def test_api_wait_zero_never_evaluates_the_probe(conversations_env, monkeypatch):
    # The pure-async path has no sync wait to gate, so it must never touch the probe.
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)

    async def _post(url, body, signature, timeout_seconds):
        return 200

    monkeypatch.setattr(delivery_api_module, "_post_callback", _post)

    async def _must_not_run() -> bool:
        raise AssertionError("the probe must not be evaluated when wait_seconds == 0")

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=0, client_connected=_must_not_run
    )
    assert result.answer is None  # 202
    await _settle()


async def test_api_wait_probe_that_raises_propagates(conversations_env, monkeypatch):
    # A probe that raises is a real fault, never a silent "connected": it propagates.
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)

    async def _post(url, body, signature, timeout_seconds):
        return 200

    monkeypatch.setattr(delivery_api_module, "_post_callback", _post)

    class _ProbeError(RuntimeError):
        pass

    async def _boom() -> bool:
        raise _ProbeError("probe failed")

    with pytest.raises(_ProbeError):
        await api_door_module.submit_api_message(
            "chat", "user-7", "hello", "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_boom
        )
    await _settle()


async def test_api_callback_retries_then_fails(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_BACKOFF_MAX_SECONDS", "0.01")
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    posted: list = []

    async def _post(url, body, signature, timeout_seconds):
        posted.append(url)
        return 500

    monkeypatch.setattr(delivery_api_module, "_post_callback", _post)

    result = await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    assert len(posted) == 2  # exhausted delivery_max_attempts
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED


async def test_a_caller_cannot_reach_another_callers_thread_by_naming_its_end_user(conversations_env, monkeypatch):
    # The api door's end-user id is caller-asserted, so the thread it keys must also carry
    # the AUTHENTICATED caller: otherwise one caller reads another's conversation memory
    # back out of the agent's own answer.
    agent = MemoryTool()
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    serve_tool(monkeypatch, agent)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    alice = await api_door_module.submit_api_message(
        "chat", "shared-user", "my lucky number is 4111", "alice", 5, client_connected=_connected
    )
    await _settle()
    bob = await api_door_module.submit_api_message(
        "chat", "shared-user", "what did I say?", "bob", WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()

    assert alice.thread_id != bob.thread_id
    assert alice.thread_id == "bridge:chat:alice/shared-user"
    assert bob.thread_id == "bridge:chat:bob/shared-user"
    # Two threads means two memories: bob's turn never saw alice's message.
    assert sorted(agent.threads) == [alice.thread_id, bob.thread_id]
    assert bob.answer is not None
    assert bob.answer.answer is not None
    assert "4111" not in bob.answer.answer
    # The record's address matches the thread it ran on, so the two never disagree.
    record = await _store().get_record(bob.message_id)
    assert record is not None
    assert record.client_address == "bob/shared-user"


def test_the_api_address_join_is_unambiguous_for_every_principal():
    # The principal is percent-encoded, so no principal/end-user pair can spell the same
    # address slot as a different pair — the separator is not forgeable.
    compose = keys_module._api_client_address
    assert compose("a/b", "c") != compose("a", "b/c")
    assert compose("a%2Fb", "c") != compose("a/b", "c")
    assert compose("a:b", "c") != compose("a", "b:c")


@pytest.mark.parametrize(("principal", "address"), [("alice", "u7"), ("a/b", "c/d"), ("a%2Fb", "c"), ("svc:x", "")])
def test_the_api_address_names_back_the_principal_it_joined(principal, address):
    assert keys_module._api_address_principal(keys_module._api_client_address(principal, address)) == principal


def test_an_address_with_no_join_names_no_principal():
    assert keys_module._api_address_principal("+15550001111") is None


async def test_an_api_caller_cannot_outrun_its_cap_by_varying_the_end_user_id(conversations_env, monkeypatch):
    # The cap keys on the caller, not on the caller-chosen end-user id, so minting a fresh
    # id per message buys no extra turns.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "2")
    caps_module._CAPS_CACHE.clear()
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    store = _store()

    for index in range(2):
        await api_door_module.submit_api_message("chat", f"u-{index}", "hi", "alice", 0, client_connected=_connected)
    await _settle()

    with pytest.raises(caps_module.AddressRateLimitedError, match="alice"):
        await api_door_module.submit_api_message("chat", "u-2", "hi", "alice", 0, client_connected=_connected)
    # The refusal wrote nothing: only the two admitted messages left records.
    assert len(await _all_record_ids(store)) == 2

    # A different caller has its own budget.
    await api_door_module.submit_api_message("chat", "u-0", "hi", "bob", 0, client_connected=_connected)
    await _settle()
    assert len(await _all_record_ids(store)) == 3


async def test_an_api_caller_cannot_drain_a_channel_addresss_bucket(conversations_env, monkeypatch):
    # The api door's bucket names the caller and the channel door's names the route and
    # the provider-attested address, so an authed caller cannot spend a phone user's budget.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool"), _api_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    # The caller spends its own single token naming the phone number as its end user.
    await api_door_module.submit_api_message("chat", "+15550002222", "hi", "alice", 0, client_connected=_connected)
    await _settle()
    with pytest.raises(caps_module.AddressRateLimitedError):
        await api_door_module.submit_api_message(
            "chat", "+15550002222", "again", "alice", 0, client_connected=_connected
        )

    # The real phone user is untouched: it is admitted and answered.
    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hello",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "echo: hello"
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_two_routes_sharing_an_address_have_independent_buckets(conversations_env, monkeypatch):
    # The bucket key carries the route, so draining one route's budget for an address
    # leaves the same address on another route fully funded.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    other = _channel_route(route_name="line-b", our_identity="+15550009999", target_kind="tool")
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool"), other), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    # The address is now over its cap ON THAT ROUTE: the next message buys a slow-down reply.
    shed = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_record = await store.get_record(shed)
    assert shed_record is not None
    assert shed_record.answer == built_in_text("slow_down")

    # The same address on the other route still gets its own turn.
    admitted = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+15550002222",
        "+15550002222",
        "three",
        "PID3",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await store.get_record(admitted)
    assert record is not None
    assert record.answer == "echo: three"
    assert record.thread_id == "bridge:line-b:+15550002222"


async def test_two_addresses_sharing_a_cap_key_share_one_turn_bucket(conversations_env, monkeypatch):
    # The bridge half of the web rotate-reset defense: two DIFFERENT conversation
    # identities that name the SAME accountable cap key share ONE turn bucket, so a
    # second identity minted under that key cannot buy itself a fresh budget.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    first = await intake_module.accept(
        "twilio",
        "+15550001111",
        "visitor-A",
        "net-bucket",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    first_record = await store.get_record(first)
    assert first_record is not None
    assert first_record.answer == "echo: one"

    # A DIFFERENT identity under the SAME cap key is already over the shared cap: it sheds.
    shed = await intake_module.accept(
        "twilio",
        "+15550001111",
        "visitor-B",
        "net-bucket",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_record = await store.get_record(shed)
    assert shed_record is not None
    assert shed_record.answer == built_in_text("slow_down")
    # ...and the two really are distinct conversations.
    assert first_record.client_address == "visitor-A"
    assert shed_record.client_address == "visitor-B"


async def test_two_api_routes_give_a_caller_independent_buckets(conversations_env, monkeypatch):
    # The api bucket key carries the route, so a caller draining its cap on one route
    # still has a full budget on another — the route qualifier the caller-scoped fix added.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    _wire(monkeypatch, FakeManager(_api_route("chat", target_kind="tool"), _api_route("account", target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    await api_door_module.submit_api_message("chat", "u-1", "hi", "alice", 0, client_connected=_connected)
    await _settle()
    # alice has spent her single token on ``chat``; a second there is refused.
    with pytest.raises(caps_module.AddressRateLimitedError, match="chat"):
        await api_door_module.submit_api_message("chat", "u-2", "hi", "alice", 0, client_connected=_connected)

    # ``account``'s budget for alice is untouched: her message there is admitted and answered.
    result = await api_door_module.submit_api_message(
        "account", "u-1", "hi", "alice", WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()
    assert result.answer is not None
    assert result.answer.answer == "echo: hi"


async def test_an_api_route_override_raises_the_cap_and_the_503_quotes_it(conversations_env, monkeypatch):
    # A route carrying ``turns_per_hour_override`` runs its callers at that rate, above the
    # global cap of 1, and the refusal names the EFFECTIVE (override) rate, not the global.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    _wire(monkeypatch, FakeManager(_api_route("chat", turns_per_hour_override=3, target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    # The override grants three turns where the global cap would have allowed one.
    for index in range(3):
        await api_door_module.submit_api_message("chat", f"u-{index}", "hi", "alice", 0, client_connected=_connected)
    await _settle()

    # The fourth is refused, and the 503 quotes the override rate of 3/hour, not the global 1.
    with pytest.raises(caps_module.AddressRateLimitedError, match="3/hour"):
        await api_door_module.submit_api_message("chat", "u-3", "hi", "alice", 0, client_connected=_connected)


async def test_a_channel_route_override_raises_the_cap_through_the_accept_path(conversations_env, monkeypatch):
    # The channel door honours ``turns_per_hour_override`` the same way the api door does: an
    # address on an overridden channel route is admitted beyond the global budget, and the
    # paid slow-down reply fires only once the OVERRIDE budget (not the global one) is spent.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(turns_per_hour_override=3, target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    # The override grants three turns where the global cap of 1 would have shed the second.
    for index in range(3):
        admitted = await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            f"msg-{index}",
            f"PID{index}",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
        await _settle()
        record = await store.get_record(admitted)
        assert record is not None
        assert record.answer == f"echo: msg-{index}"

    # Only the fourth message — past the override budget, not the global one — buys the
    # slow-down reply.
    shed = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "over",
        "PID9",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_record = await store.get_record(shed)
    assert shed_record is not None
    assert shed_record.answer == built_in_text("slow_down")


@pytest.mark.parametrize("principal", [None, "", "   "])
async def test_an_api_message_without_an_authenticated_caller_is_refused(conversations_env, monkeypatch, principal):
    # Keying a thread or a bucket on an absent principal would pool every anonymous caller
    # into one shared conversation, so the door refuses instead.
    agent = EchoTool()
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    serve_tool(monkeypatch, agent)

    with pytest.raises(errors_module.UnauthenticatedApiCallerError):
        await api_door_module.submit_api_message("chat", "u-7", "hi", principal, 5, client_connected=_connected)
    await _settle()

    assert agent.calls == []
    assert await _all_record_ids(_store()) == []
    assert caps_module.get_turn_caps()._thread_waiters == {}


async def test_api_callback_signature_verifies_under_the_row_secret(conversations_env, monkeypatch):
    import hashlib
    import hmac

    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)
    captured: list[tuple[bytes, str]] = []

    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(captured, record=lambda url, body, signature: (body, signature)),
    )

    await api_door_module.submit_api_message(
        "chat", "user-7", "hello", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    assert len(captured) == 1
    body, signature = captured[0]
    # A receiver recomputes HMAC-SHA256(callback_secret, raw_body) and compares — the
    # signature the executor sent verifies under the route's secret and nothing else.
    expected = "sha256=" + hmac.new(b"sec-1", body, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(signature, expected)
    forged = "sha256=" + hmac.new(b"wrong-secret", body, hashlib.sha256).hexdigest()
    assert not hmac.compare_digest(signature, forged)


async def test_a_pairing_code_is_stored_masked_and_answered_inline(conversations_env, monkeypatch):
    seed_target_config(conversations_env, target_name="echo")
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    _wire_tool(monkeypatch, echo)

    async def _submitted(text: str):
        result = await api_door_module.submit_api_message(
            "chat", "user-7", text, "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected
        )
        await _settle()
        record = await _store().get_record(result.message_id)
        assert result.answer is not None
        assert record is not None
        return result.answer, record

    answer, record = await _submitted("/link")
    minted = LINK_CODE_RE.search(answer.answer or "")
    assert minted is not None
    assert answer.parts is None
    assert "delivery_text" not in answer.model_dump_json()
    assert record.answer == (answer.answer or "").replace(minted.group(0), PAIR_CODE_MASK)
    assert minted.group(0) not in json.dumps(record.view())

    _, sent_back = await _submitted("it is LINK-ABCD1234")
    assert (sent_back.inbound_text, sent_back.pairing) == (f"it is {PAIR_CODE_MASK}", True)
