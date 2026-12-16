"""The input the input act takes: one holding a text or an attachment, each attachment admitted as the act takes it."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.sessions import SessionInput, SessionRecord

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.media_binding import admit_input_media


def refuse_empty_input(body: SessionInput) -> None:
    """Refuse ``body`` where it holds neither a text nor an attachment; nothing of its session is read."""
    if body.is_empty:
        raise BadRequestError("empty input")


async def admit_input(
    record: SessionRecord,
    body: SessionInput,
    *,
    principal: str,
    route_delivered: bool,
    admitted: Collection[str] = (),
) -> None:
    """Admit ``body`` as an input of ``record``'s session, binding no media; a refusal raises ``BadRequestError``.

    An attachment ``admitted`` holds was admitted before and is not admitted again.
    """
    refuse_empty_input(body)
    media_ids = [media_id for media_id in body.attachments if media_id not in admitted]
    if media_ids:
        await admit_input_media(record, media_ids, principal=principal, route_delivered=route_delivered)


__all__ = ["admit_input", "refuse_empty_input"]
