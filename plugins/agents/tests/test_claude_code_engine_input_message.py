"""The message a turn's input becomes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine.input_message import input_message
from tai42_agents.claude_code.engine.protocol import Attachment, TurnInput

PICTURE = Attachment(path=".inbox/3/a.png", media_type="image/png", kind="image")
REPORT = Attachment(path=".inbox/3/b.pdf", media_type="application/pdf", kind="document")
PICTURE_BLOCK = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "cGl4ZWxz"}}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / ".inbox/3").mkdir(parents=True)
    (tmp_path / PICTURE.path).write_bytes(b"pixels")
    return tmp_path


def _content(workspace: Path, text: str | None, *attachments: Attachment) -> Any:
    turn_input = TurnInput(text=text, attachments=list(attachments))
    return input_message(turn_input, uuid="u", workspace=workspace)["message"]["content"]


def test_a_text_is_sent_as_written_under_its_uuid(workspace: Path) -> None:
    message = input_message(TurnInput(text="/compact now", attachments=[]), uuid="u", workspace=workspace)
    assert message == {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "/compact now"}]},
        "parent_tool_use_id": None,
        "uuid": "u",
    }


def test_the_images_come_before_the_text_and_the_other_files_after_it(workspace: Path) -> None:
    text = f"look\nAttached file: {workspace}/.inbox/3/b.pdf (application/pdf)"
    assert _content(workspace, "look", REPORT, PICTURE) == [PICTURE_BLOCK, {"type": "text", "text": text}]


def test_files_alone_are_a_message(workspace: Path) -> None:
    line = {"type": "text", "text": f"Attached file: {workspace}/.inbox/3/b.pdf (application/pdf)"}
    assert _content(workspace, None, REPORT) == [line]
    assert _content(workspace, None, PICTURE) == [PICTURE_BLOCK]


def test_an_absolute_path_is_taken_as_it_is(workspace: Path) -> None:
    picture = Attachment(path=str(workspace / PICTURE.path), media_type="image/png", kind="image")
    assert _content(Path("/elsewhere"), None, picture) == [PICTURE_BLOCK]


def test_an_image_that_cannot_be_read_is_raised(workspace: Path) -> None:
    gone = Attachment(path=".inbox/3/gone.png", media_type="image/png", kind="image")
    with pytest.raises(FileNotFoundError, match=r"gone\.png"):
        _content(workspace, "look", gone)
