"""What the model reads of a call's input: each attachment as a content block, the lines handed as messages.

A media id or its served reference names one media, read by its state: a pending media of the caller's is bound to
the run's row and read; a bound one, or one the outbound store holds, is read as it is; any other is refused. A stored
file is read through the storage's one check. An image by its URL is handed on as given. An image is the library's
image block, any other file its file block. A ``user`` line's attachments are content of its message; an ``assistant``
line names each in its text.

An input is read in two steps. Its check reads every attachment but a media, whose state alone it reads, and writes
nothing, so a call refused for any reason binds no upload; its messages are made once the call goes on, each pending
media bound then.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.messages.content import create_file_block, create_image_block
from tai42_contract.app import tai42_app
from tai42_contract.interactions import MediaNotFoundError, PrincipalMediaOrigin, served_media_id
from tai42_contract.ownership import OwnershipAct
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_claims import own_pending_upload, read_settled_media
from tai42_skeleton.interactions.served_media import held_media_ids, load_served_media
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, OperationFailedError
from tai42_skeleton.operations.model_call.input import (
    Attachment,
    ImageUrl,
    ModelCallInputBody,
    StoredFile,
    UnseenLine,
)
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


@dataclass(frozen=True)
class CheckedInput:
    """An input whose content passed every refusal, its text rendered.

    ``attachments`` are the lines' in their order, then the input's own: each read, or the id of a media still to bind
    and read.
    """

    text: str | None
    content_kwargs: dict[str, Any] | None
    unseen: list[UnseenLine]
    attachments: list[ReadAttachment | str]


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


async def _servable_media(media_id: str) -> InboundMediaMeta | None:
    """The record of a bound media or of a pending one of the caller's, ``None`` for a media the outbound store holds.

    Any other is refused.
    """
    meta = await read_settled_media(media_id)
    if meta is None:
        if media_id not in await held_media_ids([media_id]):
            raise _unknown_media(media_id)
        return None
    if meta.pending and not await own_pending_upload(meta, principal=acting_principal()):
        raise _unknown_media(media_id)
    return meta


async def _bind_media(media_id: str) -> None:
    """Bind a pending media of the caller's to the run's row; any other the platform serves stays as it is."""
    meta = await _servable_media(media_id)
    if meta is None or not meta.pending:
        return
    principal = acting_principal()
    if principal is None:
        raise _unknown_media(media_id)
    origin = PrincipalMediaOrigin(principal=principal, record_id=_run_row())
    try:
        await tai42_app.media.bind_media(media_id, origin=origin)
    except MediaNotFoundError as exc:
        again = await read_settled_media(media_id)
        if again is None or again.pending or again.retiring:
            raise _unknown_media(media_id) from exc


async def _read_media(media_id: str) -> ReadAttachment:
    await _bind_media(media_id)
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


async def _checked_attachment(attachment: Attachment) -> ReadAttachment | str:
    """``attachment`` read through its form's seam; a media as its id alone, its state checked."""
    value = attachment.root
    if isinstance(value, StoredFile):
        return await _read_stored_file(value.file)
    if isinstance(value, ImageUrl):
        return _image_by_url(value.url)
    media_id = served_media_id(value) or value
    await _servable_media(media_id)
    return media_id


def _text_block(text: str, content_kwargs: dict[str, Any] | None) -> dict[str, Any]:
    """``text`` as a text block, with ``content_kwargs`` merged onto it."""
    return {"type": "text", "text": text, **(content_kwargs or {})}


def _user_message(
    text: str | None, attachments: Sequence[ReadAttachment], content_kwargs: dict[str, Any] | None = None
) -> HumanMessage:
    """A person's message: its text block, then a block per attachment."""
    blocks: list[str | dict[Any, Any]] = [_text_block(text, content_kwargs)] if text else []
    blocks += [attachment.block for attachment in attachments]
    return HumanMessage(content=blocks)


def refuse_unseen_line(index: int, line: UnseenLine) -> None:
    """Refuse a line of another role, or one with a blank content and no attachment."""
    if line.role not in ("user", "assistant") or (not line.content.strip() and not line.attachments):
        raise BadRequestError(f"unseen line {index} needs role user or assistant and a content or an attachment")


def _unseen_message(line: UnseenLine, attachments: Sequence[ReadAttachment]) -> BaseMessage:
    """A line handed: a ``user`` line's attachments as content, an ``assistant`` line's each named in its text."""
    if line.role == "user":
        return _user_message(line.content or None, attachments)
    named = [
        f"Attached file: {given.as_given()} ({read.mime})"
        for given, read in zip(line.attachments, attachments, strict=True)
    ]
    return AIMessage(content="\n".join([line.content, *named]) if line.content else "\n".join(named))


async def check_input(
    given: ModelCallInputBody, text: str | None, content_kwargs: dict[str, Any] | None
) -> CheckedInput:
    """Refuse an attachment of ``given`` the caller may not have the model read; nothing is written."""
    attachments = [*(attachment for line in given.unseen for attachment in line.attachments), *given.attachments]
    return CheckedInput(
        text=text,
        content_kwargs=content_kwargs,
        unseen=given.unseen,
        attachments=[await _checked_attachment(attachment) for attachment in attachments],
    )


async def input_messages(checked: CheckedInput) -> list[BaseMessage]:
    """The messages the call writes, the lines handed first, each media bound and read."""
    read = iter([await _read_media(item) if isinstance(item, str) else item for item in checked.attachments])
    messages = [_unseen_message(line, list(islice(read, len(line.attachments)))) for line in checked.unseen]
    messages.append(_user_message(checked.text, list(read), checked.content_kwargs))
    return messages


__all__ = ["CheckedInput", "ReadAttachment", "check_input", "input_messages", "refuse_unseen_line"]
