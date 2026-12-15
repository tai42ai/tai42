"""The user message Claude Code is sent for a turn's input."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Final

from .protocol import Attachment, TurnInput, UnseenLine

_IMAGE: Final = "image"

UNSEEN_HEADING: Final = (
    "Messages of this conversation from before the one below, oldest first, one JSON object per line; "
    'an "assistant" line was sent in this conversation, but not by you:'
)


def input_message(turn_input: TurnInput, *, uuid: str, workspace: Path) -> dict[str, Any]:
    """The message of ``turn_input`` under ``uuid``: its unseen lines, its images, then its text and other files' paths.

    Raises:
        OSError: an image's file cannot be read.
    """
    images = [_image_block(attachment, workspace) for attachment in turn_input.attachments if _is_image(attachment)]
    lines = [turn_input.text] if turn_input.text else []
    lines += [
        f"Attached file: {workspace / attachment.path} ({attachment.media_type})"
        for attachment in turn_input.attachments
        if not _is_image(attachment)
    ]
    # Claude Code runs a slash command only where the text is the message's last block.
    content = [*_unseen_blocks(turn_input.unseen), *images]
    if lines:
        content.append({"type": "text", "text": "\n".join(lines)})
    return {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
        "uuid": uuid,
    }


def _unseen_blocks(unseen: list[UnseenLine]) -> list[dict[str, Any]]:
    if not unseen:
        return []
    # JSON writes a line break inside a content as ``\n``: each entry is one line.
    entries = [json.dumps({"role": line.role, "content": line.content}) for line in unseen]
    return [{"type": "text", "text": "\n".join([UNSEEN_HEADING, *entries])}]


def _is_image(attachment: Attachment) -> bool:
    return attachment.kind == _IMAGE


def _image_block(attachment: Attachment, workspace: Path) -> dict[str, Any]:
    data = base64.b64encode((workspace / attachment.path).read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": attachment.media_type, "data": data}}
