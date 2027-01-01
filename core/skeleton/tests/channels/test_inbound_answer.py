"""The shared inbound-answer ladder ``handle_inbound_answer``.

A participant reply on a correlation key is claimed as the question's answer, and how the claim
ended drives release / bridge / retry-in-place / raise — over the minimal
:class:`~tai42_contract.channels.CorrelationStore` port, with the participant notice, the operator
alert and the conversation bridge as the observable side effects.

The claim is faked at the ladder's own names for it. The conversation bridge is captured on the
app's ``_conversation_accept`` seam, the participant channel is a registered recording fake, and the
operator alert is a PLATFORM EVENT captured on the hooks manager's ``on_event``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome, Correlation
from tai42_contract.conversations import BlankInboundTextError
from tai42_contract.interactions.models import AnswerMismatchPolicy
from tests._fakes.addressing_channels import FailingNotifyChannel, NotifyRecordingChannel
from tests._fakes.worded_line import serve_worded_line

from tai42_skeleton.app.instance import app
from tai42_skeleton.channels import inbound as inbound_module
from tai42_skeleton.channels.inbound import (
    ANSWER_REJECTED_EVENT_TOPIC,
    INBOUND_UNROUTED_EVENT_TOPIC,
    AnswerForwardError,
    InboundAnswerOutcome,
    InboundBridge,
    handle_inbound_answer,
)
from tai42_skeleton.hooks import manager_reach

from .._deployment_settings import set_public_base_url
from .._fakes.hooks_manager import RecordingHooksManager

_CALLBACK_URL = "https://host.example/api/interactions/callback/tkt"
_INTERACTION_ID = "int-42"


class FakeStore:
    """A :class:`CorrelationStore` over one in-memory record; records releases."""

    def __init__(self, entry: Correlation | None) -> None:
        self._entry = entry
        self.released: list[str] = []

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        return True

    async def get_correlation(self, key: str) -> Correlation | None:
        return self._entry

    async def release_correlation(self, key: str) -> None:
        self.released.append(key)


def _entry(**overrides) -> Correlation:
    base = {
        "callback_url": _CALLBACK_URL,
        "interaction_id": _INTERACTION_ID,
        "ttl_deadline": datetime.now(UTC) + timedelta(minutes=5),
    }
    base.update(overrides)
    return Correlation(**base)


def _bridge(
    *, owns_retry_notice: bool = False, reply_to_medium_message_id: str | None = None, locale: str | None = None
) -> InboundBridge:
    return InboundBridge(
        channel_id="fakechan",
        our_identity="op-1",
        client_address="+15550001111",
        cap_key="+15550001111",
        provider_message_id="prov-msg-1",
        medium_message_id=None,
        reply_to_medium_message_id=reply_to_medium_message_id,
        bridge_text="hello there",
        owns_retry_notice=owns_retry_notice,
        locale=locale,
    )


@pytest.fixture
def wired(monkeypatch, register_channel):
    """Register a recording participant channel and capture the conversation-bridge and
    operator-event seams. Yields a namespace of the captured side effects."""
    channel = register_channel("fakechan", NotifyRecordingChannel())

    accept_calls: list[SimpleNamespace] = []

    async def _fake_accept(
        channel_id,
        our_identity,
        client_address,
        cap_key,
        text,
        provider_message_id,
        medium_message_id,
        reply_to_medium_message_id,
        params=None,
        form=None,
        attachments=None,
        location=None,
        locale=None,
        form_tag=None,
    ):
        accept_calls.append(
            SimpleNamespace(
                channel=channel_id,
                our_identity=our_identity,
                client_address=client_address,
                cap_key=cap_key,
                text=text,
                provider_message_id=provider_message_id,
                medium_message_id=medium_message_id,
                reply_to_medium_message_id=reply_to_medium_message_id,
                params=params,
                locale=locale,
            )
        )
        return "bridged-msg-1"

    monkeypatch.setattr(app, "_conversation_accept", _fake_accept)

    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    # The host-pin fails CLOSED when the public base is unset, so configure it to the
    # host _CALLBACK_URL is on; the pin-specific tests re-point it via _pin_public_base.
    _pin_public_base(monkeypatch, "https://host.example")

    return SimpleNamespace(channel=channel, accept_calls=accept_calls, events=hooks.events)


def _refused(reason: str | None, *, field: str | None = None, retry_in_place: bool = True) -> AnswerClaim:
    return AnswerClaim(AnswerClaimOutcome.REFUSED, reason=reason, field=field, retry_in_place=retry_in_place)


_ANSWERED = AnswerClaim(AnswerClaimOutcome.ANSWERED)
_GONE = AnswerClaim(AnswerClaimOutcome.GONE)


def _stub_claim(monkeypatch, claim: AnswerClaim | None = None, *, raises: Exception | None = None, state=None):
    """Replace the claim: every ticket names the ask, and the answer's claim ends as ``claim`` or raises.

    Records what each answer was claimed with.
    """
    calls: list[SimpleNamespace] = []

    async def _resolve(ticket):
        return _INTERACTION_ID, state

    async def _claim(interaction_id, state, answer, *, replies, **beside):
        calls.append(SimpleNamespace(interaction_id=interaction_id, answer=answer, **beside))
        if raises is not None:
            raise raises
        assert claim is not None
        return claim

    monkeypatch.setattr(inbound_module, "resolve_claim", _resolve)
    monkeypatch.setattr(inbound_module, "claim_typed_answer", _claim)
    return calls


def _claimed(**beside) -> SimpleNamespace:
    """The call a claim of the answer ``yes`` makes."""
    bare = {
        "params": None,
        "medium_message_id": None,
        "reply_to_medium_message_id": None,
        "refusal_bridged": False,
    }
    return SimpleNamespace(interaction_id=_INTERACTION_ID, answer="yes", ticket="tkt", **{**bare, **beside})


# -- 1. miss: side-effect-free ---------------------------------------------------


async def test_no_correlation_returns_and_touches_nothing(wired, monkeypatch):
    store = FakeStore(None)
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="hi", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.NO_CORRELATION
    # Zero side effects on the miss path: no claim, no release, no bridge, no
    # notice, no event.
    assert claim_calls == []
    assert store.released == []
    assert wired.channel.notifications == []
    assert wired.accept_calls == []
    assert wired.events == []


# -- 2. recorded: forwarded + released ------------------------------------------------


async def test_a_recorded_answer_releases_and_forwards(wired, monkeypatch):
    store = FakeStore(_entry())
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.FORWARDED
    assert result.retry_reason is None  # a recorded answer carries no reason
    assert result.retry_field is None
    # The answer was claimed verbatim; the correlation was released; nothing
    # else happened.
    assert claim_calls == [_claimed()]
    assert store.released == ["k"]
    assert wired.channel.notifications == []
    assert wired.accept_calls == []
    assert wired.events == []


# -- 3. an ended ask: released + bridged --------------------------------------------------


async def test_a_gone_ask_releases_and_bridges(wired, monkeypatch):
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _GONE)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="late reply", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED
    assert result.retry_reason is None  # the claim never judged this answer
    assert store.released == ["k"]
    # The reply is bridged as a fresh turn with the bridge fields verbatim.
    assert len(wired.accept_calls) == 1
    call = wired.accept_calls[0]
    assert call.channel == "fakechan"
    assert call.our_identity == "op-1"
    assert call.client_address == "+15550001111"
    assert call.cap_key == "+15550001111"
    assert call.text == "hello there"
    assert call.provider_message_id == "prov-msg-1"
    # A gone ask needs no participant notice or operator event — it is a normal bridge.
    assert wired.channel.notifications == []
    assert wired.events == []


@pytest.mark.parametrize(
    "ended",
    [
        AnswerClaim(AnswerClaimOutcome.ALREADY_ANSWERED),
        AnswerClaim(AnswerClaimOutcome.WITHDRAWN, reason="ask int-42 was withdrawn (cancelled)"),
        AnswerClaim(AnswerClaimOutcome.CLOSED, reason="interaction is not a reacting form"),
        AnswerClaim(AnswerClaimOutcome.CALLER_ASK, reason="answerable only by the calling run"),
    ],
    ids=lambda claim: claim.outcome.value,
)
async def test_a_reply_an_ask_takes_no_more_is_bridged(wired, monkeypatch, caplog, ended):
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, ended)

    with caplog.at_level(logging.WARNING, logger=inbound_module.logger.name):
        result = await handle_inbound_answer(
            channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
        )

    assert result.outcome is InboundAnswerOutcome.BRIDGED
    assert result.retry_reason is None
    assert store.released == ["k"]
    assert [call.text for call in wired.accept_calls] == ["hello there"]
    assert wired.channel.notifications == []
    assert wired.events == []
    [line] = [record.getMessage() for record in caplog.records if record.name == inbound_module.logger.name]
    assert ended.outcome.value in line
    assert ended.reason is None or ended.reason in line


async def test_a_ticket_of_nothing_is_a_gone_ask(wired, monkeypatch):
    async def _nothing(ticket):
        return None

    monkeypatch.setattr(inbound_module, "resolve_claim", _nothing)
    store = FakeStore(_entry())

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="late", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED
    assert store.released == ["k"]
    assert [call.text for call in wired.accept_calls] == ["hello there"]


# -- 4. refused, retryable: KEPT + participant notice + one alert ---------------------------


async def test_a_refusal_retryable_keeps_correlation_notifies_and_alerts_once(wired, monkeypatch):
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _refused("Please answer with yes or no.", field="reply"))

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="maybe", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    # The claim's reason/field ride back on the result for a channel that owns its notice.
    assert result.retry_reason == "Please answer with yes or no."
    assert result.retry_field == "reply"
    # The correlation is KEPT so the participant's next reply resolves the same ask.
    assert store.released == []
    assert wired.accept_calls == []
    # The participant is told what's expected: the notice carries the claim's reason and
    # is sent from the ask's identity to the participant address.
    assert len(wired.channel.notifications) == 1
    notice = wired.channel.notifications[0]
    assert "Please answer with yes or no." in notice.message
    assert notice.recipient == "+15550001111"
    assert notice.sender_identity == "op-1"
    # Exactly one platform event on the answer-rejected topic, carrying the full
    # fact payload (channel, interaction, reason, field, retry_in_place=True).
    assert len(wired.events) == 1
    event = wired.events[0]
    assert event.topic == ANSWER_REJECTED_EVENT_TOPIC == "interactions_answer_rejected"
    assert event.payload == {
        "channel": "fakechan",
        "interaction_id": _INTERACTION_ID,
        "client_address": "+15550001111",
        "our_identity": "op-1",
        "reason": "Please answer with yes or no.",
        "field": "reply",
        "retry_in_place": True,
        # Default bridge: core sent the generic notice, so it owns it.
        "notice_owner": "core",
        # Default ask policy is retry.
        "policy": "retry",
    }


@pytest.mark.parametrize(
    ("policy", "bridged"), [(AnswerMismatchPolicy.BRIDGE, True), (AnswerMismatchPolicy.RETRY, False)]
)
async def test_the_ladder_tells_the_claim_it_bridges_a_refusal_under_bridge(wired, monkeypatch, policy, bridged):
    claims = _stub_claim(monkeypatch, _refused("Please answer with yes or no."))

    await handle_inbound_answer(
        channel_id="fakechan",
        correlation_key="k",
        answer="yes",
        store=FakeStore(_entry(on_mismatch=policy)),
        bridge=_bridge(),
    )

    assert claims == [_claimed(refusal_bridged=bridged)]
    assert len(wired.accept_calls) == bridged


# -- 4b. refused, retryable with owns_retry_notice: KEPT, NO core notice, event tagged --


async def test_a_refusal_retryable_owns_retry_notice_skips_core_notice_keeps_and_alerts(wired, monkeypatch):
    # A channel that owns its correction surface (owns_retry_notice=True) must NOT be
    # double-messaged: core SKIPS its participant notice, but still keeps the correlation and
    # still emits the operator event tagged notice_owner="channel".
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _refused("Please pick a listed option.", field="choice"))

    result = await handle_inbound_answer(
        channel_id="fakechan",
        correlation_key="k",
        answer="maybe",
        store=store,
        bridge=_bridge(owns_retry_notice=True),
    )

    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    # The claim's specific reason/field ride back for the channel to render its own error.
    assert result.retry_reason == "Please pick a listed option."
    assert result.retry_field == "choice"
    # Correlation KEPT so the channel's re-ask resolves the same ask.
    assert store.released == []
    # Core sent NO participant notice — the channel owns it.
    assert wired.channel.notifications == []
    # The operator event still fires, tagged with the channel as the notice owner.
    assert len(wired.events) == 1
    assert wired.events[0].payload["notice_owner"] == "channel"
    assert wired.events[0].payload["retry_in_place"] is True
    assert wired.events[0].payload["reason"] == "Please pick a listed option."


async def test_a_refusal_hard_mismatch_ignores_owns_retry_notice_and_core_notices(wired, monkeypatch):
    # owns_retry_notice applies ONLY to the retryable path: a closed ask's correction
    # surface is moot, so core ALWAYS sends the final notice and owns it.
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _refused("This question is closed.", retry_in_place=False))

    result = await handle_inbound_answer(
        channel_id="fakechan",
        correlation_key="k",
        answer="nope",
        store=store,
        bridge=_bridge(owns_retry_notice=True),
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED
    assert len(wired.channel.notifications) == 1  # core still notices on a hard mismatch
    assert wired.events[0].payload["notice_owner"] == "core"


# -- 5. refused, non-retryable: released + final notice + alert + bridged -------------


async def test_a_refusal_non_retryable_releases_notifies_alerts_and_bridges(wired, monkeypatch):
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _refused("That question no longer accepts this answer.", retry_in_place=False))

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="nope", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED
    # A hard-mismatch BRIDGED still carries the claim's reason (the ask judged the answer).
    assert result.retry_reason == "That question no longer accepts this answer."
    assert result.retry_field is None
    # The hard-mismatch seam: released, participant told the question is closed, operator
    # alerted, and the reply bridged as a fresh turn.
    assert store.released == ["k"]
    assert len(wired.channel.notifications) == 1
    assert "That question no longer accepts this answer." in wired.channel.notifications[0].message
    # The hard-mismatch event carries retry_in_place=False and core owns the notice.
    assert len(wired.events) == 1
    assert wired.events[0].topic == ANSWER_REJECTED_EVENT_TOPIC
    assert wired.events[0].payload["retry_in_place"] is False
    assert wired.events[0].payload["reason"] == "That question no longer accepts this answer."
    assert wired.events[0].payload["notice_owner"] == "core"
    assert len(wired.accept_calls) == 1
    assert wired.accept_calls[0].text == "hello there"


# -- 6. a claim that failed: raises, correlation kept, no notice/alert -----------


@pytest.mark.parametrize(
    ("ending", "raised", "text"),
    [
        (
            {"claim": AnswerClaim(AnswerClaimOutcome.HANDLER_FAILED, reason="the handler timed out")},
            AnswerForwardError,
            "the submit check of question int-42 failed",
        ),
        ({"raises": ConnectionError("store unreachable")}, ConnectionError, "store unreachable"),
    ],
    ids=["submit check", "store fault"],
)
async def test_a_failed_claim_raises_and_keeps_the_correlation(wired, monkeypatch, ending, raised, text):
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, **ending)

    with pytest.raises(raised, match=f"^{text}$"):
        await handle_inbound_answer(
            channel_id="fakechan", correlation_key="k", answer="x", store=store, bridge=_bridge()
        )

    # Kept for the webhook redelivery to re-run the ladder; no participant/operator noise.
    assert store.released == []
    assert wired.channel.notifications == []
    assert wired.events == []
    assert wired.accept_calls == []


# -- 7. a notify failure on a refusal is swallowed -------------------------------


async def test_a_refusal_retryable_notify_failure_is_swallowed(register_channel, monkeypatch):
    # A participant-notice failure must never turn a handled rejection into a lost
    # webhook: the event still fires and RETRY_KEPT still returns.
    failing = register_channel("fakechan", FailingNotifyChannel())

    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    _pin_public_base(monkeypatch, "https://host.example")

    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _refused("bad"))

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="maybe", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    assert failing.calls == 1  # the notice was attempted
    assert store.released == []
    assert len(hooks.events) == 1  # the event still fired despite the notify failure


def _pin_public_base(monkeypatch, base: str | None) -> None:
    """Point the handler's host-pinning at ``base`` (the configured public base)."""
    set_public_base_url(monkeypatch, base)


# -- security carry-in (a): callback_url host pinning ----------------------------


async def test_callback_host_mismatch_releases_and_treats_as_no_correlation(wired, monkeypatch):
    # A stored callback_url whose host is not the configured public base (a poisoned or
    # stale store entry) must NEVER claim the answer: the reservation is released, the reply
    # is treated as uncorrelated (the caller bridges it), and nothing is claimed. A
    # best-effort operator event fires — carrying the reason, NEVER the URL/ticket.
    _pin_public_base(monkeypatch, "https://host.example")
    store = FakeStore(_entry(callback_url="https://evil.example/api/interactions/callback/tkt"))
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="hi", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.NO_CORRELATION
    assert claim_calls == []  # nothing was claimed
    assert store.released == ["k"]  # the poisoned reservation is dropped
    assert wired.channel.notifications == []
    assert wired.accept_calls == []
    # The callback-discarded event fired with the right payload and NO url/ticket.
    assert len(wired.events) == 1
    event = wired.events[0]
    assert event.topic == inbound_module.CALLBACK_DISCARDED_EVENT_TOPIC == "interactions_callback_discarded"
    assert event.payload == {
        "channel": "fakechan",
        "interaction_id": _INTERACTION_ID,
        "client_address": "+15550001111",
        "reason": "host_mismatch",
    }
    assert "callback_url" not in event.payload
    assert "evil.example" not in str(event.payload)  # the URL never leaks into the event


async def test_callback_host_match_claims(wired, monkeypatch):
    # The stored callback host equals the configured public base -> the normal claim.
    _pin_public_base(monkeypatch, "https://host.example")
    store = FakeStore(_entry())  # _CALLBACK_URL is on host.example
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.FORWARDED
    assert claim_calls == [_claimed()]
    assert store.released == ["k"]


@pytest.mark.parametrize(
    "callback_url",
    [
        "https://host.example/admin",
        "https://host.example/api/interactions/callback/../../admin",
        "https://host.example/api/interactions/callback/tkt?x=1",
        "https://u:p@host.example/api/interactions/callback/tkt",
        "https://host.example/api/interactions/callback/tkt/extra",
    ],
)
async def test_callback_on_the_right_host_but_not_the_minted_path_is_discarded(wired, monkeypatch, callback_url):
    # Same host, another route or shape: the pin refuses it (path_mismatch), nothing is claimed.
    _pin_public_base(monkeypatch, "https://host.example")
    store = FakeStore(_entry(callback_url=callback_url))
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.NO_CORRELATION
    assert claim_calls == []
    assert store.released == ["k"]
    assert len(wired.events) == 1
    assert wired.events[0].payload["reason"] == "path_mismatch"


async def test_callback_with_an_explicit_default_port_claims(wired, monkeypatch):
    # ``:443`` is the same origin as the portless public base: the minted shape, accepted.
    _pin_public_base(monkeypatch, "https://host.example")
    explicit = "https://host.example:443/api/interactions/callback/tkt"
    store = FakeStore(_entry(callback_url=explicit))
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.FORWARDED
    assert claim_calls == [_claimed()]


async def test_callback_pin_fails_closed_when_public_base_unset(wired, monkeypatch):
    # No configured public base -> FAIL-CLOSED (never claim with an unpinnable callback):
    # release, discard, and treat as no correlation; the discarded event names the reason.
    _pin_public_base(monkeypatch, None)
    store = FakeStore(_entry(callback_url="https://anything.example/api/interactions/callback/tkt"))
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.NO_CORRELATION
    assert claim_calls == []
    assert store.released == ["k"]
    assert len(wired.events) == 1
    assert wired.events[0].topic == inbound_module.CALLBACK_DISCARDED_EVENT_TOPIC
    assert wired.events[0].payload["reason"] == "public_base_unset"


async def test_callback_pin_fails_closed_on_malformed_url(wired, monkeypatch):
    # A stored callback URL with a malformed port makes urlparse().port raise ValueError:
    # FAIL-CLOSED (treat as a mismatch), release, discard, event reason "malformed_url".
    _pin_public_base(monkeypatch, "https://host.example")
    store = FakeStore(_entry(callback_url="https://host.example:notaport/api/interactions/callback/tkt"))
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.NO_CORRELATION
    assert claim_calls == []
    assert store.released == ["k"]
    assert len(wired.events) == 1
    assert wired.events[0].payload["reason"] == "malformed_url"


# -- _bridge: an unrouted reply is acked, a blank bridge text raises --------------


async def test_the_bridge_tolerates_unrouted_reply(wired, monkeypatch):
    # An address with no bound route is nothing to bridge — the ladder acks it (BRIDGED)
    # and never re-raises, so a permanently-unrouted message can't provoke a provider
    # retry-storm.
    async def _raising_accept(*args, **kwargs):
        raise LookupError("no route")

    monkeypatch.setattr(app, "_conversation_accept", _raising_accept)
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _GONE)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="x", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED  # handled, not rethrown
    assert store.released == ["k"]


async def test_the_bridge_raises_on_a_blank_bridge_text(wired, monkeypatch):
    # A channel reads the participant's words before it routes them, so a blank bridge text
    # is a channel fault: the conversation seam's refusal propagates out of the ladder.
    async def _refusing_accept(channel_id, our_identity, client_address, cap_key, text, *args, **kwargs):
        if not text.strip():
            raise BlankInboundTextError("blank inbound text")
        return "turn-1"

    monkeypatch.setattr(app, "_conversation_accept", _refusing_accept)
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _GONE)
    blank = _bridge().model_copy(update={"bridge_text": "  "})

    with pytest.raises(BlankInboundTextError, match="blank inbound text"):
        await handle_inbound_answer(channel_id="fakechan", correlation_key="k", answer="x", store=store, bridge=blank)


async def test_unrouted_reply_emits_platform_event(wired, monkeypatch):
    # A reply whose address has no bound route: _bridge catches LookupError, emits the
    # distinct unrouted platform event naming the channel + address, and still acks
    # (BRIDGED, never a re-raise that would provoke a provider retry-storm).
    async def _raising_accept(*args, **kwargs):
        raise LookupError("no route")

    monkeypatch.setattr(app, "_conversation_accept", _raising_accept)
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _GONE)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="x", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED  # still acked, no re-raise
    unrouted = [e for e in wired.events if e.topic == INBOUND_UNROUTED_EVENT_TOPIC]
    assert len(unrouted) == 1
    assert unrouted[0].payload == {
        "channel": "fakechan",
        "client_address": "+15550001111",
        "reason": "no_route",
    }


# -- security carry-in (b): rejection-reason truncation --------------------------


@pytest.mark.parametrize(
    ("reason", "carried"),
    [
        ("x" * 1000, "x" * 299 + "…"),
        ("x" * 300, "x" * 300),
    ],
)
async def test_a_refusal_reason_is_truncated_in_notice_and_event(wired, monkeypatch, reason, carried):
    # A pathological claim reason must not blow up the participant notice or the persisted
    # event: the reason is bounded to 300 chars before either use, a cut one ending with "…".
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _refused(reason))

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="maybe", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    # The result carries the SAME bounded reason the notice/event use.
    assert result.retry_reason == carried
    assert len(wired.events) == 1
    assert wired.events[0].payload["reason"] == carried
    assert len(wired.events[0].payload["reason"]) == 300
    assert len(wired.channel.notifications) == 1
    # The notice carries the bounded reason and nothing more of the original.
    assert carried in wired.channel.notifications[0].message
    assert "x" * 301 not in wired.channel.notifications[0].message


# -- params seam symmetry: bridge params ride BOTH arms --------------------------


def _bridge_with_params() -> InboundBridge:
    return InboundBridge(
        channel_id="fakechan",
        our_identity="op-1",
        client_address="+15550001111",
        cap_key="+15550001111",
        provider_message_id="prov-msg-1",
        medium_message_id="medium-7",
        reply_to_medium_message_id="medium-3",
        bridge_text="hello there",
        params={"reply_id": "wamid.X", "referral": "ad-42"},
    )


async def test_bridge_params_are_claimed_alongside_the_answer(wired, monkeypatch):
    # The enrichment params are claimed beside the answer,
    # landing on InteractionResponse.params for the asking run.
    store = FakeStore(_entry())
    claim_calls = _stub_claim(monkeypatch, _ANSWERED)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=store, bridge=_bridge_with_params()
    )

    assert result.outcome is InboundAnswerOutcome.FORWARDED
    assert claim_calls == [
        _claimed(
            params={"reply_id": "wamid.X", "referral": "ad-42"},
            medium_message_id="medium-7",
            reply_to_medium_message_id="medium-3",
        )
    ]


async def test_bridge_params_pass_to_accept_on_the_bridge_arm(wired, monkeypatch):
    # On the BRIDGE arm (a gone ask) the SAME params reach accept as entry params — the
    # seam symmetry, so enrichment is never dropped on either arm.
    store = FakeStore(_entry())
    _stub_claim(monkeypatch, _GONE)

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="late", store=store, bridge=_bridge_with_params()
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED
    assert len(wired.accept_calls) == 1
    assert wired.accept_calls[0].params == {"reply_id": "wamid.X", "referral": "ad-42"}
    assert wired.accept_calls[0].medium_message_id == "medium-7"
    assert wired.accept_calls[0].reply_to_medium_message_id == "medium-3"


# -- on_mismatch policy: retry (default) vs bridge (digression) on a refusal --------


async def test_a_refusal_bridge_policy_keeps_correlation_bridges_and_sends_no_notice(wired, monkeypatch):
    from tai42_contract.channels import InboundAnswerOutcome

    # A bridge-policy ask treats an unmatched reply as a DIGRESSION: the correlation is KEPT
    # (the ask stays parked), NO participant notice is sent, and the reply is handed to the
    # conversation as a fresh routed turn through the STANDARD target-agnostic accept door
    # (a tool route and an agent route are dispatched identically). The operator event still fires, tagged bridge.
    store = FakeStore(_entry(on_mismatch=AnswerMismatchPolicy.BRIDGE))
    _stub_claim(monkeypatch, _refused("not a valid choice"))

    result = await handle_inbound_answer(
        channel_id="fakechan",
        correlation_key="k",
        answer="tell me something else",
        store=store,
        bridge=_bridge_with_params(),
    )

    assert result.outcome is InboundAnswerOutcome.BRIDGED_KEPT
    assert store.released == []  # the ask stays parked — only a real answer or timeout ends it
    assert wired.channel.notifications == []  # no participant notice on the digression
    # The reply entered through the standard accept door, carrying its enrichment params.
    assert len(wired.accept_calls) == 1
    assert wired.accept_calls[0].client_address == "+15550001111"
    assert wired.accept_calls[0].params == {"reply_id": "wamid.X", "referral": "ad-42"}
    # One operator event, tagged with the bridge policy and no participant notice owner.
    assert len(wired.events) == 1
    assert wired.events[0].payload["policy"] == "bridge"
    assert wired.events[0].payload["notice_owner"] == "none"


async def test_a_refusal_retry_policy_is_the_default_and_tags_the_event(wired, monkeypatch):
    from tai42_contract.channels import InboundAnswerOutcome

    # A default (retry) ask: correlation kept, participant notified,
    # reply NOT bridged, and the operator event carries policy="retry".
    store = FakeStore(_entry())  # default on_mismatch == retry
    _stub_claim(monkeypatch, _refused("not a valid choice"))

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="nope", store=store, bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    assert store.released == []
    assert len(wired.channel.notifications) == 1  # the retry notice
    assert wired.accept_calls == []  # a retry never bridges
    assert len(wired.events) == 1
    assert wired.events[0].payload["policy"] == "retry"


# -- The words of a refusal: the route's own in the conversation's language, else the built-in ones --


_REFUSAL_TEXTS = {
    "answer_rejected": {"de": "Passt nicht: {reason}", "fr": "Non : {reason}"},
    "answer_rejected_final": {"de": "Geschlossen: {reason}", "fr": "Terminé : {reason}"},
    "no_reason_retry": {"de": "Falsches Format.", "fr": "Mauvais format."},
    "no_reason_final": {"de": "Nicht angenommen.", "fr": "Refusé."},
}


@pytest.mark.parametrize(
    ("retry", "reason", "built_in", "german", "french"),
    [
        (
            True,
            "Too short.",
            "Sorry, that didn't match what the question expects. Too short. Please try again.",
            "Passt nicht: Too short.",
            "Non : Too short.",
        ),
        (
            True,
            None,
            "Sorry, that didn't match what the question expects. The answer wasn't in the expected format. "
            "Please try again.",
            "Passt nicht: Falsches Format.",
            "Non : Mauvais format.",
        ),
        (
            False,
            "Too late.",
            "Sorry, that answer wasn't accepted and this question is now closed. Too late.",
            "Geschlossen: Too late.",
            "Terminé : Too late.",
        ),
        (
            False,
            None,
            "Sorry, that answer wasn't accepted and this question is now closed. The answer wasn't accepted.",
            "Geschlossen: Nicht angenommen.",
            "Terminé : Refusé.",
        ),
    ],
)
async def test_a_refusal_is_told_in_the_route_s_words(wired, monkeypatch, retry, reason, built_in, german, french):
    _stub_claim(monkeypatch, _refused(reason, retry_in_place=retry))

    async def told() -> str:
        await handle_inbound_answer(
            channel_id="fakechan", correlation_key="k", answer="huh", store=FakeStore(_entry()), bridge=_bridge()
        )
        return wired.channel.notifications[-1].message

    serve_worded_line(monkeypatch)
    assert await told() == built_in
    line = serve_worded_line(monkeypatch, **_REFUSAL_TEXTS)
    assert await told() == german
    line.speaks("+15550001111", "fr")
    assert await told() == french


async def test_a_refusal_whose_words_cannot_be_read_is_told_in_the_built_in_ones(wired, monkeypatch, caplog):
    line = serve_worded_line(monkeypatch, **_REFUSAL_TEXTS)

    async def fault() -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(line, "list_routes", fault)
    _stub_claim(monkeypatch, _refused("Too short."))

    await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="huh", store=FakeStore(_entry()), bridge=_bridge()
    )

    assert wired.channel.notifications[0].message.startswith("Sorry, that didn't match what the question expects.")
    assert any(record.levelno == logging.ERROR and record.exc_info for record in caplog.records)


@pytest.mark.parametrize(
    ("policy", "reads", "reason"),
    [(AnswerMismatchPolicy.RETRY, 1, "Bitte Text."), (AnswerMismatchPolicy.BRIDGE, 0, "answer must be a string")],
)
async def test_a_refusal_reads_its_words_once_and_only_where_a_person_is_told(
    wired, monkeypatch, policy, reads, reason
):
    line = serve_worded_line(monkeypatch, answer_not_text={"de": "Bitte Text."}, **_REFUSAL_TEXTS)
    _stub_claim(monkeypatch, _ANSWERED)

    async def claim(*_args, replies, **_beside) -> AnswerClaim:
        return _refused(await replies.text("answer_not_text"))

    monkeypatch.setattr(inbound_module, "claim_typed_answer", claim)
    store = FakeStore(_entry(on_mismatch=policy))

    await handle_inbound_answer(channel_id="fakechan", correlation_key="k", answer=1, store=store, bridge=_bridge())

    assert line.reads == reads
    assert wired.events[0].payload["reason"] == reason
    assert [sent.message for sent in wired.channel.notifications] == [f"Passt nicht: {reason}"] * reads


async def test_a_form_its_own_check_refuses_is_told_in_one_sentence_with_its_fields(wired, monkeypatch):
    fields = "Time: Schon vergeben."
    serve_worded_line(monkeypatch, answer_rejected={"de": "Passt nicht: {reason}"})
    _stub_claim(monkeypatch, AnswerClaim(AnswerClaimOutcome.REFUSED, reason=fields, errors={"slot": "Schon vergeben."}))

    result = await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="x", store=FakeStore(_entry()), bridge=_bridge()
    )

    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    assert result.retry_reason == fields
    assert [sent.message for sent in wired.channel.notifications] == [f"Passt nicht: {fields}"]


async def test_an_answer_that_is_taken_reads_no_words(wired, monkeypatch):
    line = serve_worded_line(monkeypatch, **_REFUSAL_TEXTS)
    _stub_claim(monkeypatch, _ANSWERED)

    await handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer="yes", store=FakeStore(_entry()), bridge=_bridge()
    )

    assert line.reads == 0


@pytest.mark.parametrize(
    ("retry", "french", "stated"), [(True, "Non : Court.", "No: Court."), (False, "Terminé : Court.", "Over: Court.")]
)
async def test_a_refusal_is_told_in_the_language_of_the_message_that_answered(
    wired, monkeypatch, retry, french, stated
):
    line = serve_worded_line(
        monkeypatch,
        answer_rejected={"de": "Nein: {reason}", "fr": "Non : {reason}", "en": "No: {reason}"},
        answer_rejected_final={"de": "Aus: {reason}", "fr": "Terminé : {reason}", "en": "Over: {reason}"},
    )
    _stub_claim(monkeypatch, _refused("Court.", retry_in_place=retry))

    async def told() -> str:
        await handle_inbound_answer(
            channel_id="fakechan",
            correlation_key="k",
            answer="huh",
            store=FakeStore(_entry()),
            bridge=_bridge(locale="fr"),
        )
        return wired.channel.notifications[-1].message

    assert await told() == french
    # The language the run stated goes before the message's.
    line.speaks("+15550001111", "en")
    assert await told() == stated


@pytest.mark.parametrize(
    ("claim", "policy"),
    [
        (_GONE, AnswerMismatchPolicy.RETRY),
        (_refused("no", retry_in_place=False), AnswerMismatchPolicy.RETRY),
        (_refused("no"), AnswerMismatchPolicy.BRIDGE),
    ],
)
async def test_a_bridged_reply_enters_with_the_language_of_its_message(wired, monkeypatch, claim, policy):
    _stub_claim(monkeypatch, claim)

    await handle_inbound_answer(
        channel_id="fakechan",
        correlation_key="k",
        answer="late",
        store=FakeStore(_entry(on_mismatch=policy)),
        bridge=_bridge(locale="fr"),
    )

    assert [call.locale for call in wired.accept_calls] == ["fr"]
