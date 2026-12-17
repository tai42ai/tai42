"""The input the input act takes: one holding a text or an attachment, each attachment admitted as the act takes it."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.sessions import SessionInput, SessionRecord

from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.sessions.input_content import InputContentRefusedError
from tai42_skeleton.sessions.input_media import admit_step_media, refuse_unread_images
from tai42_skeleton.sessions.input_shaping import ShapedInput


def refuse_empty_input(body: SessionInput) -> None:
    """Refuse ``body`` where it holds neither a text nor an attachment; nothing of its session is read."""
    if body.is_empty:
        raise InputContentRefusedError("empty input")


async def admit_shaped_input(
    shaped: ShapedInput, *, principal: str, admitted: Collection[str] = ()
) -> list[InboundMediaMeta]:
    """Refuse an empty ``shaped`` and admit each media a step adds to it (:func:`admit_step_media`); those admitted."""
    refuse_empty_input(SessionInput(text=shaped.text, attachments=shaped.attachments))
    return await admit_step_media(shaped, principal=principal, admitted=admitted)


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
    refuse_unread_images(record.kind, await admit_shaped_input(shaped, principal=principal, admitted=admitted))


__all__ = ["admit_input", "admit_shaped_input", "refuse_empty_input"]
