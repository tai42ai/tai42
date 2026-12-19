"""What the model reads of a call's input: each attachment as a content block, the lines handed as messages.

A media id or its served reference names one media, read by its state: a pending media of the caller's is bound to
the run's row and read; a bound one is read as it is; any other is refused. A stored file is read through the
storage's one check. An image by its URL is handed on as given. An image is the library's image block, any other file
its file block. A ``user`` line's attachments are content of its message; an ``assistant`` line names each in its
text.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.messages.content import create_file_block, create_image_block
from tai42_contract.app import tai42_app
from tai42_contract.interactions import MediaNotFoundError, MediaOrigin, served_media_id
from tai42_contract.ownership import OwnershipAct
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.interactions.media_claims import read_settled_media
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, OperationFailedError
from tai42_skeleton.operations.model_call.input import Attachment, ImageUrl, StoredFile, UnseenLine
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.operations.store_keys import checked_store_key
from tai42_skeleton.storage.ownership import reached_file

_UNLABELLED_BYTES = "application/octet-stream"

#: The mime an image by its URL is named with, the platform reading nothing of it.
_IMAGE_BY_URL = "image/*"


@dataclass(frozen=True)
class ReadAttachment:
    """An attachment read: its content block and the mime it is named with."""

    block: dict[str, Any]
    mime: str


def _block_of(data: bytes, mime: str) -> dict[str, Any]:
    encoded = base64.b64encode(data).decode("ascii")
    if mime.startswith("image/"):
        return dict(create_image_block(base64=encoded, mime_type=mime))
    return dict(create_file_block(base64=encoded, mime_type=mime))


def _unknown_media(media_id: str) -> BadRequestError:
    return BadRequestError(f"media {media_id} is unknown, expired or not yours")


def _run_row() -> str:
    """The run row a pending media is bound to: the row the dispatch scope deposited."""
    context = current_state_context()
    run = context.run if context is not None else None
    if run is None:
        raise OperationFailedError("a pending media is bound to the run's row, and this run has none")
    return run


async def _bound_media_id(media_id: str) -> None:
    """Bind a pending media of the caller's to the run's row; another principal's and a retiring one are refused.

    A bound media stays as it is, and so does one the ingest holds no record of, whose read decides.
    """
    meta = await read_settled_media(media_id)
    if meta is None:
        return
    if meta.retiring:
        raise _unknown_media(media_id)
    if not meta.pending:
        return
    if meta.owner_principal != acting_principal():
        raise _unknown_media(media_id)
    origin = MediaOrigin(
        channel_id=meta.owner_channel_id, participant_identity=meta.owner_participant_identity, message_id=_run_row()
    )
    try:
        await tai42_app.media.bind_media(media_id, origin=origin)
    except MediaNotFoundError as exc:
        again = await read_settled_media(media_id)
        if again is None or again.pending or again.retiring:
            raise _unknown_media(media_id) from exc


async def _read_media(reference: str) -> ReadAttachment:
    media_id = served_media_id(reference) or reference
    await _bound_media_id(media_id)
    try:
        media = await load_served_media(media_id, max_bytes=None)
    except MediaNotFoundError as exc:
        raise _unknown_media(media_id) from exc
    return ReadAttachment(block=_block_of(media.data, media.mime), mime=media.mime)


async def _read_stored_file(resource_id: str) -> ReadAttachment:
    checked_store_key(resource_id)
    provider = require_storage_provider()
    await reached_file(resource_id, OwnershipAct.READ)
    try:
        stored = await provider.load_object(resource_id)
    except FileNotFoundError as exc:
        raise NotFoundError(f"resource {resource_id!r} not found") from exc
    mime = stored.content_type or _UNLABELLED_BYTES
    return ReadAttachment(block=_block_of(stored.data, mime), mime=mime)


def _image_by_url(url: str) -> ReadAttachment:
    mime = url[len("data:") :].partition(",")[0].split(";", 1)[0] if url.startswith("data:") else _IMAGE_BY_URL
    return ReadAttachment(block=dict(create_image_block(url=url)), mime=mime)


async def read_attachment(attachment: Attachment) -> ReadAttachment:
    """``attachment`` read through its form's seam, as the content block the model reads."""
    value = attachment.root
    if isinstance(value, StoredFile):
        return await _read_stored_file(value.file)
    if isinstance(value, ImageUrl):
        return _image_by_url(value.url)
    return await _read_media(value)


def text_block(text: str, content_kwargs: dict[str, Any] | None) -> dict[str, Any]:
    """``text`` as a text block, with ``content_kwargs`` merged onto it."""
    return {"type": "text", "text": text, **(content_kwargs or {})}


async def user_message(
    text: str | None, attachments: list[Attachment], content_kwargs: dict[str, Any] | None = None
) -> HumanMessage:
    """A person's message: its text block, then a block per attachment."""
    blocks: list[str | dict[Any, Any]] = [text_block(text, content_kwargs)] if text else []
    blocks += [(await read_attachment(attachment)).block for attachment in attachments]
    return HumanMessage(content=blocks)


def refuse_unseen_line(index: int, line: UnseenLine) -> None:
    """Refuse a line of another role, or one with a blank content and no attachment."""
    if line.role not in ("user", "assistant") or (not line.content.strip() and not line.attachments):
        raise BadRequestError(f"unseen line {index} needs role user or assistant and a content or an attachment")


async def unseen_message(line: UnseenLine) -> BaseMessage:
    """A line handed: a ``user`` line's attachments as content, an ``assistant`` line's each named in its text."""
    if line.role == "user":
        return await user_message(line.content or None, line.attachments)
    named = [
        f"Attached file: {attachment.as_given()} ({(await read_attachment(attachment)).mime})"
        for attachment in line.attachments
    ]
    return AIMessage(content="\n".join([line.content, *named]) if line.content else "\n".join(named))


__all__ = [
    "ReadAttachment",
    "read_attachment",
    "refuse_unseen_line",
    "text_block",
    "unseen_message",
    "user_message",
]
