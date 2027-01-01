"""The user message Claude Code is sent for a turn's input."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Final

from .protocol import ABSENT, Attachment, TurnInput, UnseenLine

_IMAGE: Final = "image"

UNSEEN_HEADING: Final = (
    "Messages of this conversation from before the one below, oldest first, one JSON object per line; "
    'an "assistant" line was sent in this conversation, but not by you:'
)


def input_message(turn_input: TurnInput, *, uuid: str, workspace: Path) -> dict[str, Any]:
    """The message of ``turn_input`` under ``uuid``: its unseen lines, the lines' images and its own, then its text.

    A file's conversion result that is an image follows the file's own.

    Raises:
        OSError: an image's file cannot be read.
    """
    line_files = [attachment for line in turn_input.unseen for attachment in line.attachments]
    images = [
        _image_block(file, workspace)
        for attachment in [*line_files, *turn_input.attachments]
        for file in _with_result(attachment)
        if _is_image(file)
    ]
    lines = [turn_input.text] if turn_input.text else []
    lines += [
        f"Attached file: {_named_file(attachment, workspace)}"
        for attachment in turn_input.attachments
        if not _is_image(attachment) or _has_outcome(attachment)
    ]
    # Claude Code runs a slash command only where the text is the message's last block.
    content = [*_unseen_blocks(turn_input.unseen, workspace), *images]
    if lines:
        content.append({"type": "text", "text": "\n".join(lines)})
    return {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
        "uuid": uuid,
    }


def _unseen_blocks(unseen: list[UnseenLine], workspace: Path) -> list[dict[str, Any]]:
    if not unseen:
        return []
    # JSON writes a line break inside a content as ``\n``: each entry is one line.
    entries = [json.dumps(_unseen_entry(line, workspace)) for line in unseen]
    return [{"type": "text", "text": "\n".join([UNSEEN_HEADING, *entries])}]


def _unseen_entry(line: UnseenLine, workspace: Path) -> dict[str, Any]:
    entry: dict[str, Any] = {"role": line.role, "content": line.content}
    if line.attachments:
        entry["attachments"] = [_named_file(attachment, workspace) for attachment in line.attachments]
    return entry


def _named_file(attachment: Attachment, workspace: Path) -> str:
    """The file by its path and type, with its conversion's result or why it could not be converted."""
    named = f"{workspace / attachment.path} ({attachment.media_type})"
    if attachment.converted is not ABSENT:
        named += f", converted to {_named_file(attachment.converted, workspace)}"
    if attachment.conversion_error is not ABSENT:
        named += f", which could not be converted: {attachment.conversion_error}"
    return named


def _with_result(attachment: Attachment) -> list[Attachment]:
    return [attachment] if attachment.converted is ABSENT else [attachment, attachment.converted]


def _has_outcome(attachment: Attachment) -> bool:
    return attachment.converted is not ABSENT or attachment.conversion_error is not ABSENT


def _is_image(attachment: Attachment) -> bool:
    return attachment.kind == _IMAGE


def _image_block(attachment: Attachment, workspace: Path) -> dict[str, Any]:
    data = base64.b64encode((workspace / attachment.path).read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": attachment.media_type, "data": data}}
