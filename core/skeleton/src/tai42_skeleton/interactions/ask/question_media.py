"""The media a question names: its display media and the stored pictures of its form's pages."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tai42_contract.interactions import AnswerFormat, MediaItem
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.interactions.ask.delivery import form_pages
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore


def question_media(
    media: Sequence[MediaItem] | None, fmt: AnswerFormat, format_payload: dict[str, Any] | None
) -> list[MediaItem]:
    """The media a question of ``fmt`` names: ``media`` and its form's pictures."""
    from tai42_skeleton.conversations.turn.message_media import form_pictures

    return [*(media or []), *form_pictures(form_pages(fmt, format_payload))]


async def stored_question_media(interaction_id: str) -> list[MediaItem]:
    """The media the stored question ``interaction_id`` names; none where the store holds it no more."""
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await store.get_state(r, interaction_id)
    if state is None:
        return []
    question = state.request
    return question_media(question.media, question.answer_format, question.format_payload)


__all__ = ["question_media", "stored_question_media"]
