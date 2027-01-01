"""A session's ask: what it may not name, its draft and its delivery.

Inside a session every ask of a person is the session's: the machinery's ``ask`` hands the session's asker the
question, so the kind's ask, a tool's ask, an elicitation and a nested run's ask take one path. The ask is addressed
to the session's owner, stored toward the machinery with the platform's one ``session_answer`` continuation, and
delivered through the session's door; a ``form`` reaches its channel rendered or as a link to the session's question
card.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

from pydantic import BaseModel
from tai42_contract.states import StateContext
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.ask import validate
from tai42_skeleton.interactions.ask.park import AsyncParkBinding
from tai42_skeleton.interactions.ask.prepared import AskDraft, PreparedAsk, draft_ask
from tai42_skeleton.interactions.ask.session_frames import session_ask_frames
from tai42_skeleton.interactions.ask.shape import AskShape
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.tools.stage_frames import current_record_frames

#: The platform's one continuation every session ask is stored toward.
SESSION_ANSWER_TOOL: Final = "session_answer"


class AnsweredAddress(NamedTuple):
    """The participant address a session's turn answers: its channel, the recipient, the route's identity and name."""

    channel: str
    recipient: str
    sender_identity: str | None
    route_name: str | None


def elsewhere_refusal(argument: str) -> str:
    """The refusal of an argument that would address or deliver a session's ask elsewhere."""
    return (
        "an ask inside a session is addressed to the session's owner through the session's door: "
        f"{argument} is not read here"
    )


def refuse_elsewhere(owner: str, *, audience: str | None, channel: str | None, recipient: str | None) -> None:
    """Refuse an ``audience`` that is not ``owner``, a ``channel`` and a ``recipient`` on a session's ask."""
    if audience is not None and audience != owner:
        raise ValueError(elsewhere_refusal("audience"))
    if channel is not None:
        raise ValueError(elsewhere_refusal("channel"))
    if recipient is not None:
        raise ValueError(elsewhere_refusal("recipient"))


@dataclass(frozen=True)
class SessionAskPlace:
    """Where a session's ask is stored and sent: its session, owner, continuation binding and channel address.

    ``identity`` and ``fingerprint`` are the bound identity the ask's continuation runs as; ``state_context`` the
    context of the act that raised it; ``address`` the one the turn answers, ``None`` where it answers no channel.
    """

    session_id: str
    owner: str
    identity: str
    fingerprint: str
    state_context: StateContext | None
    address: AnsweredAddress | None


async def draft_session_ask(
    place: SessionAskPlace,
    shape: AskShape,
    *,
    answer_format: str,
    schema: type[BaseModel] | dict[str, Any] | None,
    verifier: Any,
    expiry_at: datetime,
) -> AskDraft:
    """Check and draft a session's ask: addressed to its owner, async toward ``session_answer``, resumed at expiry.

    Its ``form`` is checked as the in-app inbox checks one and nothing of a channel: the delivery decides what the
    channel takes.
    """
    channel, recipient, sender_identity, route_name = place.address or (None, None, None, None)
    validation = await validate.validate_ask_arguments(
        shape.question,
        answer_format=answer_format,
        options=shape.options,
        schema=schema,
        data=shape.data,
        pages=shape.pages,
        timeout=None,
        link=shape.link,
        verifier=verifier,
        channel=channel,
        recipient=recipient,
        audience=place.owner,
        mode="async",
        expiry_at=expiry_at,
        to="user",
        payload=shape.payload,
        reaction_tool=shape.reaction_tool,
        reactions=shape.reactions,
        time_zone=shape.time_zone,
        session=place.session_id,
    )
    binding = AsyncParkBinding(
        continuation_tool=SESSION_ANSWER_TOOL,
        continuation_identity=place.identity,
        continuation_fingerprint=place.fingerprint,
        continuation_state_context=place.state_context,
        record_frames=current_record_frames(),
    )
    return await draft_ask(
        validation,
        shape,
        binding,
        schema=validation.schema,
        verifier=validation.verifier,
        channel=channel,
        recipient=recipient,
        sender_identity=sender_identity,
        route_name=route_name,
        mode="async",
        timeout=None,
        expiry_at=expiry_at,
        to="user",
        on_expiry="resume",
        session=place.session_id,
    )


async def deliver_session_ask(prepared: PreparedAsk, session_id: str) -> None:
    """Send a session's ask to its channel, where it has one: rendered, or as a link to the session's question card.

    The send is recorded as the session's own words.
    """
    if prepared.channel is None:
        return
    if prepared.channel_obj is None:
        raise AssertionError("a session's ask with a channel carries the channel")
    frames = session_ask_frames(prepared.channel, prepared.channel_obj, prepared.delivery_frame(), session_id)
    await prepared.deliver_frames(frames, session_id=session_id)


async def session_ask_held(interaction_id: str) -> bool:
    """Whether the session's ask ``interaction_id`` reached the machinery: its state is held, or its withdrawn mark.

    A person's cancel leaves the mark alone, and its end reaches the session by the ask's continuation.
    """
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        if await store.get_state(r, interaction_id) is not None:
            return True
        return await store.withdrawn_mark(r, interaction_id) is not None


__all__ = [
    "SESSION_ANSWER_TOOL",
    "AnsweredAddress",
    "SessionAskPlace",
    "deliver_session_ask",
    "draft_session_ask",
    "elsewhere_refusal",
    "refuse_elsewhere",
    "session_ask_held",
]
