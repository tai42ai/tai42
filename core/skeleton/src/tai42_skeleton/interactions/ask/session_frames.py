"""The frames a session's ask is delivered on: its rendered frame, or a link to its question card.

A session's ask always reaches its channel. A ``form`` the channel cannot render — it delivers no forms, the
schema lies outside the channel's subset or limits, or the form reacts and the channel routes no reactions —
goes out as the link frame: the ask's text form and the address of the session's page, where the question
card answers it. A ``form`` the channel can render goes out rendered, with the link frame behind it for a
typed refusal at its send. A ``free`` ask goes out as a ``text`` ask, the reply's text its answer. Every other format
is its one frame.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from tai42_contract.channels import Channel, ChannelDelivery
from tai42_contract.interactions import AnswerFormat

from tai42_skeleton.interactions.ask.delivery import DeliveryFrames
from tai42_skeleton.interactions.ask.validate import refuse_unrenderable_channel_form
from tai42_skeleton.interactions.form_schema import option_fields_of
from tai42_skeleton.plugins.settings import hosted_ui_settings
from tai42_skeleton.settings.public_base_url import public_base_url_settings

logger = logging.getLogger(__name__)


def question_card_url(session_id: str) -> str:
    """The absolute address of the page holding ``session_id``'s question cards."""
    base = public_base_url_settings().base_url
    if base is None:
        raise RuntimeError("a session's question card has no address: TAI_PUBLIC_BASE_URL is unset")
    path = hosted_ui_settings().sessions_path.rstrip("/")
    return f"{base}{path}/{quote(session_id, safe='')}"


def link_frame(frame: ChannelDelivery, card_url: str) -> ChannelDelivery:
    """``frame``'s ask as a link: its text form, with ``card_url`` where the channel puts the answer link.

    The link frame carries no form part and no per-send wording: it draws the channel's own link line.
    """
    return ChannelDelivery(
        interaction_id=frame.interaction_id,
        recipient=frame.recipient,
        sender_identity=frame.sender_identity,
        question=frame.question,
        answer_format=AnswerFormat.EXTERNAL.value,
        media=frame.media,
        on_mismatch=frame.on_mismatch,
        callback_url=card_url,
        timeout_at=frame.timeout_at,
        time_zone=frame.time_zone,
        sensitive=frame.sensitive,
    )


def _renders_form(channel: str, channel_obj: Channel, frame: ChannelDelivery) -> bool:
    """Whether ``channel_obj`` renders the form ``frame`` by the machinery's one check of a channel form."""
    try:
        refuse_unrenderable_channel_form(
            channel,
            channel_obj,
            frame.schema,
            frame.question,
            option_fields=option_fields_of(frame.data),
            reacting=frame.reactions is not None,
            time_zone=frame.time_zone,
        )
    except ValueError as exc:
        # The link frame answers the same ask on the question card: the ask is delivered either way.
        logger.info(
            "session ask %s goes to channel %r as a link to its question card: %s", frame.interaction_id, channel, exc
        )
        return False
    return True


def session_ask_frames(channel: str, channel_obj: Channel, frame: ChannelDelivery, session_id: str) -> DeliveryFrames:
    """The frames session ``session_id``'s ask, rendered as ``frame``, is delivered on over ``channel_obj``."""
    if frame.answer_format == AnswerFormat.FREE:
        frame = frame.model_copy(update={"answer_format": AnswerFormat.TEXT.value})
    if frame.answer_format != AnswerFormat.FORM:
        return DeliveryFrames(first=frame, fallback=None)
    link = link_frame(frame, question_card_url(session_id))
    if _renders_form(channel, channel_obj, frame):
        return DeliveryFrames(first=frame, fallback=link)
    return DeliveryFrames(first=link, fallback=None)


__all__ = ["link_frame", "question_card_url", "session_ask_frames"]
