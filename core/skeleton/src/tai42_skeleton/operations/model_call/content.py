"""What the model reads of a call's input: each attachment as a content block, the lines handed as messages.

A media id or its served reference names one media, read by its state: a pending media of the caller's is bound to
the run's row and read; a bound one, or one the outbound store holds, is read as it is; any other is refused. A stored
file is read through the storage's one check. An image by its URL is handed on as given. An image is the library's
image block, any other file its file block. A ``user`` line's attachments are content of its message; an ``assistant``
line names each in its text.

An input is read in two steps. Its check reads every attachment, a pending media's bytes among them, and writes
nothing, so a refused input binds no upload; each pending media is bound once the call goes on.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.messages.content import create_file_block, create_image_block
from tai42_contract.app import tai42_app
from tai42_contract.interactions import MediaNotFoundError, PrincipalMediaOrigin, served_media_id
from tai42_contract.ownership import OwnershipAct
from tai42_kit.llm.image_blocks import ImageLinkRefusedError, check_image_links
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.interactions.media_claims import media_refusal, read_settled_media
from tai42_skeleton.interactions.served_media import load_own_pending_upload, load_served_media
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
from tai42_skeleton.template.data_uri import data_uri_type

_UNLABELLED_BYTES = "application/octet-stream"

#: The mime an image by its web URL is named with, the platform reading nothing of it.
_IMAGE_BY_URL = "image/*"


@dataclass(frozen=True)
class ReadAttachment:
    """An attachment read: its content block and the mime it is named with."""

    block: dict[str, Any]
    mime: str


@dataclass(frozen=True)
class CheckedInput:
    """An input whose content passed every refusal: the messages the call writes, the lines handed first.

    ``uploads`` are the pending media still to bind, each with the owner its bind names.
    """

    messages: list[BaseMessage]
    uploads: dict[str, PrincipalMediaOrigin]


def _block_of(data: bytes, mime: str) -> dict[str, Any]:
    encoded = base64.b64encode(data).decode("ascii")
    if mime.startswith("image/"):
        return dict(create_image_block(base64=encoded, mime_type=mime))
    return dict(create_file_block(base64=encoded, mime_type=mime))


def _run_row() -> str:
    """The run row a pending media is bound to: the row the dispatch scope deposited."""
    context = current_state_context()
    run = context.run if context is not None else None
    if run is None:
        raise OperationFailedError("a pending media is bound to the run's row, and this run has none")
    return run


async def _read_media(media_id: str, uploads: dict[str, PrincipalMediaOrigin]) -> ReadAttachment:
    """The media's block; a pending upload of the caller's is added to ``uploads``, any other not served is refused."""
    principal = acting_principal()
    try:
        media = await load_own_pending_upload(media_id, principal=principal)
        if media is not None and principal is not None:
            uploads[media_id] = PrincipalMediaOrigin(principal=principal, record_id=_run_row())
        else:
            media = await load_served_media(media_id, max_bytes=None)
    except MediaNotFoundError as exc:
        raise media_refusal(media_id) from exc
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
    return ReadAttachment(block=dict(create_image_block(url=url)), mime=data_uri_type(url) or _IMAGE_BY_URL)


async def _read_attachment(attachment: Attachment, uploads: dict[str, PrincipalMediaOrigin]) -> ReadAttachment:
    """``attachment`` read through its form's seam, a pending upload it names added to ``uploads``."""
    value = attachment.root
    if isinstance(value, StoredFile):
        return await _read_stored_file(value.file)
    if isinstance(value, ImageUrl):
        return _image_by_url(value.url)
    return await _read_media(served_media_id(value) or value, uploads)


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
        f"Attached file: {given.name_in_text()} ({read.mime})"
        for given, read in zip(line.attachments, attachments, strict=True)
    ]
    return AIMessage(content="\n".join([line.content, *named]) if line.content else "\n".join(named))


def refuse_unsent_image_links(given: ModelCallInputBody, provider: str) -> None:
    """Refuse an image by its link where the model is handed it and ``provider`` takes none."""
    handed = [*(line.attachments for line in given.unseen if line.role == "user"), given.attachments]
    urls = [item.root.url for attachments in handed for item in attachments if isinstance(item.root, ImageUrl)]
    if all(data_uri_type(url) is not None for url in urls):
        return
    try:
        check_image_links(provider)
    except ImageLinkRefusedError as exc:
        raise BadRequestError(str(exc)) from exc


async def check_input(
    given: ModelCallInputBody, text: str | None, content_kwargs: dict[str, Any] | None
) -> CheckedInput:
    """Read ``given``, refusing an attachment the caller may not have the model read; nothing is written."""
    uploads: dict[str, PrincipalMediaOrigin] = {}
    messages = [
        _unseen_message(line, [await _read_attachment(attachment, uploads) for attachment in line.attachments])
        for line in given.unseen
    ]
    read = [await _read_attachment(attachment, uploads) for attachment in given.attachments]
    messages.append(_user_message(text, read, content_kwargs))
    return CheckedInput(messages=messages, uploads=uploads)


async def bind_uploads(checked: CheckedInput) -> None:
    """Bind each pending media of the input to the run's row; one a record took meanwhile stays that record's."""
    for media_id, origin in checked.uploads.items():
        try:
            await tai42_app.media.bind_media(media_id, origin=origin)
        except MediaNotFoundError as exc:
            again = await read_settled_media(media_id)
            if again is None or again.pending or again.retiring:
                raise media_refusal(media_id) from exc


__all__ = [
    "CheckedInput",
    "ReadAttachment",
    "bind_uploads",
    "check_input",
    "refuse_unseen_line",
    "refuse_unsent_image_links",
]
