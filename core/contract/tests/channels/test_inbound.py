"""Tests for the inbound shapes: the answer ladder's, the claims' and the message reaction's."""

from __future__ import annotations

from typing import Any

import pytest


def _inbound_bridge_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "channel_id": "telegram",
        "our_identity": "op-1",
        "client_address": "+15550001111",
        "cap_key": "+15550001111",
        "provider_message_id": "prov-1",
        "bridge_text": "hello",
        "medium_message_id": None,
        "reply_to_medium_message_id": None,
    }
    base.update(overrides)
    return base


def test_inbound_bridge_owns_retry_notice_defaults_false():
    from tai42_contract.channels import InboundBridge

    bridge = InboundBridge(**_inbound_bridge_kwargs())
    assert bridge.owns_retry_notice is False  # additive default keeps text channels untouched
    assert InboundBridge(**_inbound_bridge_kwargs(owns_retry_notice=True)).owns_retry_notice is True


def test_inbound_bridge_is_frozen():
    from pydantic import ValidationError

    from tai42_contract.channels import InboundBridge

    bridge = InboundBridge(**_inbound_bridge_kwargs())
    with pytest.raises(ValidationError):
        bridge.bridge_text = "changed"


def test_inbound_answer_result_defaults_and_frozen():
    from pydantic import ValidationError

    from tai42_contract.channels import InboundAnswerOutcome, InboundAnswerResult

    result = InboundAnswerResult(outcome=InboundAnswerOutcome.FORWARDED)
    assert result.retry_reason is None
    assert result.retry_field is None
    with pytest.raises(ValidationError):
        result.retry_reason = "changed"


def test_inbound_answer_result_carries_reason_and_field():
    from tai42_contract.channels import InboundAnswerOutcome, InboundAnswerResult

    result = InboundAnswerResult(
        outcome=InboundAnswerOutcome.RETRY_KEPT, retry_reason="pick a listed option", retry_field="choice"
    )
    assert result.outcome is InboundAnswerOutcome.RETRY_KEPT
    assert result.retry_reason == "pick a listed option"
    assert result.retry_field == "choice"


def test_inbound_answer_types_exported():
    import tai42_contract.channels as channels_module

    for name in ("InboundBridge", "InboundAnswerOutcome", "InboundAnswerResult", "AnswerForwardError"):
        assert name in channels_module.__all__


def test_inbound_bridge_requires_medium_message_id():
    from pydantic import ValidationError

    from tai42_contract.channels import InboundBridge

    kwargs = _inbound_bridge_kwargs()
    kwargs.pop("medium_message_id")
    with pytest.raises(ValidationError, match="medium_message_id"):
        InboundBridge(**kwargs)
    assert InboundBridge(**_inbound_bridge_kwargs(medium_message_id=None)).medium_message_id is None
    assert InboundBridge(**_inbound_bridge_kwargs(medium_message_id="42")).medium_message_id == "42"


def test_inbound_bridge_requires_reply_to_medium_message_id():
    from pydantic import ValidationError

    from tai42_contract.channels import InboundBridge

    kwargs = _inbound_bridge_kwargs()
    kwargs.pop("reply_to_medium_message_id")
    with pytest.raises(ValidationError, match="reply_to_medium_message_id"):
        InboundBridge(**kwargs)
    assert InboundBridge(**_inbound_bridge_kwargs()).reply_to_medium_message_id is None
    quoting = InboundBridge(**_inbound_bridge_kwargs(reply_to_medium_message_id="41"))
    assert quoting.reply_to_medium_message_id == "41"


def test_an_answer_claim_carries_only_what_its_outcome_has():
    from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome

    answered = AnswerClaim(AnswerClaimOutcome.ANSWERED)
    assert (answered.reason, answered.field, answered.errors, answered.retry_in_place) == (None, None, None, True)
    refused = AnswerClaim(AnswerClaimOutcome.REFUSED, reason="too long", field="note", retry_in_place=False)
    assert (refused.reason, refused.field, refused.retry_in_place) == ("too long", "note", False)


def test_a_reaction_claim_tells_an_empty_update_from_none():
    from tai42_contract.channels import ReactionClaim

    assert ReactionClaim(update={}) != ReactionClaim(gone=True)
    assert ReactionClaim(refused="no such field").update is None


def _message_reaction_in_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "event_id": "ev-1",
        "emoji": "👍",
        "removed": False,
        "participant": "alice",
        "medium_message_id": "m-1",
    }
    base.update(overrides)
    return base


def test_a_message_reaction_in_keeps_the_channel_s_facts():
    from pydantic import ValidationError

    from tai42_contract.channels import MessageReactionIn

    reaction = MessageReactionIn(**_message_reaction_in_kwargs())
    assert reaction.model_dump() == _message_reaction_in_kwargs()
    removal = MessageReactionIn(**_message_reaction_in_kwargs(emoji=None, removed=True, participant=None))
    assert (removal.emoji, removal.removed, removal.participant) == (None, True, None)
    with pytest.raises(ValidationError):
        reaction.emoji = "+1"


def test_a_message_reaction_in_refuses_an_unknown_key():
    from pydantic import ValidationError

    from tai42_contract.channels import MessageReactionIn

    with pytest.raises(ValidationError, match="extra_forbidden"):
        MessageReactionIn(**_message_reaction_in_kwargs(note="x"))


@pytest.mark.parametrize("field", list(_message_reaction_in_kwargs()))
def test_a_message_reaction_in_requires_every_field(field: str):
    from pydantic import ValidationError

    from tai42_contract.channels import MessageReactionIn

    kwargs = _message_reaction_in_kwargs()
    kwargs.pop(field)
    with pytest.raises(ValidationError, match=f"(?s){field}.*missing"):
        MessageReactionIn(**kwargs)


@pytest.mark.parametrize("field", ["event_id", "emoji", "participant", "medium_message_id"])
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_message_reaction_in_refuses_a_blank_value(field: str, blank: str):
    from pydantic import ValidationError

    from tai42_contract.channels import MessageReactionIn

    with pytest.raises(ValidationError, match=f"(?s){field}.*non-blank"):
        MessageReactionIn(**_message_reaction_in_kwargs(**{field: blank}))
