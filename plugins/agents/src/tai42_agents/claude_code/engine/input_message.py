"""The user message Claude Code is sent for a turn's input."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Final

from .protocol import Attachment, TurnInput

_IMAGE: Final = "image"


def input_message(turn_input: TurnInput, *, uuid: str, workspace: Path) -> dict[str, Any]:
    """The message of ``turn_input`` under ``uuid``: its images as blocks, then its text and its other files' paths.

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
    content = [*images, {"type": "text", "text": "\n".join(lines)}] if lines else images
    return {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
        "uuid": uuid,
    }


def _is_image(attachment: Attachment) -> bool:
    return attachment.kind == _IMAGE


def _image_block(attachment: Attachment, workspace: Path) -> dict[str, Any]:
    data = base64.b64encode((workspace / attachment.path).read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": attachment.media_type, "data": data}}
