"""The input the input act takes: one holding a text or an attachment, each attachment admitted as the act takes it."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.sessions import SessionInput, SessionRecord

from tai42_skeleton.interactions.media_claims import refuse_added_pending_media
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.input_media import admit_input_media
from tai42_skeleton.sessions.input_shaping import ShapedInput


def refuse_empty_input(body: SessionInput) -> None:
    """Refuse ``body`` where it holds neither a text nor an attachment; nothing of its session is read."""
    if body.is_empty:
        raise BadRequestError("empty input")


async def admit_input(
    record: SessionRecord,
    shaped: ShapedInput,
    *,
    principal: str,
    admitted: Collection[str] = (),
) -> None:
    """Admit ``shaped`` as an input of ``record``'s session, claiming no media; a refusal raises ``BadRequestError``.

    An attachment ``admitted`` holds was admitted before and is not admitted again; any other must be a media a record
    holds. A pending upload a line of ``unseen`` names is refused as such an attachment is.
    """
    refuse_empty_input(SessionInput(text=shaped.text, attachments=shaped.attachments))
    media_ids = [media_id for media_id in shaped.attachments if media_id not in admitted]
    if media_ids:
        await admit_input_media(record, media_ids, principal=principal)
    for media_id in dict.fromkeys(media_id for line in shaped.unseen for media_id in line.attachments):
        await refuse_added_pending_media(media_id, principal=principal)


__all__ = ["admit_input", "refuse_empty_input"]
