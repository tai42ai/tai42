"""The message a turn's input becomes."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine.input_message import input_message
from tai42_agents.claude_code.engine.protocol import Attachment, TurnInput, UnseenLine

PICTURE = Attachment(path=".inbox/3/a.png", media_type="image/png", kind="image")
REPORT = Attachment(path=".inbox/3/b.pdf", media_type="application/pdf", kind="document")
PICTURE_BLOCK = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "cGl4ZWxz"}}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / ".inbox/3").mkdir(parents=True)
    (tmp_path / PICTURE.path).write_bytes(b"pixels")
    return tmp_path


def _content(workspace: Path, text: str | None, *attachments: Attachment) -> Any:
    turn_input = TurnInput(text=text, attachments=list(attachments), unseen=[])
    return input_message(turn_input, uuid="u", workspace=workspace)["message"]["content"]


def test_a_text_is_sent_as_written_under_its_uuid(workspace: Path) -> None:
    message = input_message(TurnInput(text="/compact now", attachments=[], unseen=[]), uuid="u", workspace=workspace)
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


UNSEEN_HEADING = (
    "Messages of this conversation from before the one below, oldest first, one JSON object per line; "
    'an "assistant" line was sent in this conversation, but not by you:'
)


def test_the_unseen_lines_are_the_first_block_one_json_object_each_oldest_first(workspace: Path) -> None:
    unseen = [
        UnseenLine(role="user", content="/status\nplease", attachments=[]),
        UnseenLine(role="assistant", content='It is "up".', attachments=[]),
    ]
    turn_input = TurnInput(text="/compact", attachments=[PICTURE], unseen=unseen)
    content = input_message(turn_input, uuid="u", workspace=workspace)["message"]["content"]
    lines = [
        UNSEEN_HEADING,
        '{"role": "user", "content": "/status\\nplease"}',
        '{"role": "assistant", "content": "It is \\"up\\"."}',
    ]
    assert content == [{"type": "text", "text": "\n".join(lines)}, PICTURE_BLOCK, {"type": "text", "text": "/compact"}]


def test_no_unseen_line_adds_no_block(workspace: Path) -> None:
    assert _content(workspace, "look") == [{"type": "text", "text": "look"}]


LINE_PICTURE = Attachment(path=".inbox/3/c.png", media_type="image/png", kind="image")
LINE_REPORT = Attachment(path=".inbox/3/d.pdf", media_type="application/pdf", kind="document")
LINE_DRAWING = Attachment(path=".inbox/3/e.jpg", media_type="image/jpeg", kind="image")


def test_a_line_s_files_are_named_in_its_entry_and_its_images_follow_the_lines_before_the_input_s(
    workspace: Path,
) -> None:
    (workspace / LINE_PICTURE.path).write_bytes(b"first")
    (workspace / LINE_DRAWING.path).write_bytes(b"second")
    unseen = [
        UnseenLine(role="user", content="see these", attachments=[LINE_PICTURE, LINE_REPORT]),
        UnseenLine(role="assistant", content="Seen.", attachments=[]),
        UnseenLine(role="user", content="and this", attachments=[LINE_DRAWING]),
    ]
    turn_input = TurnInput(text="/compact", attachments=[PICTURE], unseen=unseen)
    content = input_message(turn_input, uuid="u", workspace=workspace)["message"]["content"]
    named = [f"{workspace}/.inbox/3/c.png (image/png)", f"{workspace}/.inbox/3/d.pdf (application/pdf)"]
    drawing = f"{workspace}/.inbox/3/e.jpg (image/jpeg)"
    lines = [
        UNSEEN_HEADING,
        json.dumps({"role": "user", "content": "see these", "attachments": named}),
        '{"role": "assistant", "content": "Seen."}',
        json.dumps({"role": "user", "content": "and this", "attachments": [drawing]}),
    ]
    first = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "Zmlyc3Q="}}
    second = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "c2Vjb25k"}}
    assert content == [
        {"type": "text", "text": "\n".join(lines)},
        first,
        second,
        PICTURE_BLOCK,
        {"type": "text", "text": "/compact"},
    ]


def test_a_line_s_image_that_cannot_be_read_is_raised(workspace: Path) -> None:
    gone = Attachment(path=".inbox/3/gone.png", media_type="image/png", kind="image")
    unseen = [UnseenLine(role="user", content="", attachments=[gone])]
    turn_input = TurnInput(text="look", attachments=[], unseen=unseen)
    with pytest.raises(FileNotFoundError, match=r"gone\.png"):
        input_message(turn_input, uuid="u", workspace=workspace)


REPORT_TEXT = Attachment(path=".inbox/3/b.txt", media_type="text/plain", kind="document")
LOCKED = "The document is locked."


def test_a_converted_file_is_named_with_its_result(workspace: Path) -> None:
    named = f"{workspace}/.inbox/3/b.pdf (application/pdf), converted to {workspace}/.inbox/3/b.txt (text/plain)"
    assert _content(workspace, "look", replace(REPORT, converted=REPORT_TEXT)) == [
        {"type": "text", "text": f"look\nAttached file: {named}"}
    ]


def test_a_file_that_could_not_be_converted_is_named_with_the_reason(workspace: Path) -> None:
    named = f"{workspace}/.inbox/3/b.pdf (application/pdf), which could not be converted: {LOCKED}"
    assert _content(workspace, "look", replace(REPORT, conversion_error=LOCKED)) == [
        {"type": "text", "text": f"look\nAttached file: {named}"}
    ]


def test_a_result_that_is_an_image_is_sent_as_one_and_named(workspace: Path) -> None:
    named = f"{workspace}/.inbox/3/b.pdf (application/pdf), converted to {workspace}/.inbox/3/a.png (image/png)"
    assert _content(workspace, "look", replace(REPORT, converted=PICTURE)) == [
        PICTURE_BLOCK,
        {"type": "text", "text": f"look\nAttached file: {named}"},
    ]


@pytest.mark.parametrize("outcome", ["converted", "conversion_error"])
def test_an_image_with_an_outcome_is_sent_as_one_and_named_with_it(workspace: Path, outcome: str) -> None:
    if outcome == "converted":
        picture = replace(PICTURE, converted=REPORT_TEXT)
        said = f"converted to {workspace}/.inbox/3/b.txt (text/plain)"
    else:
        picture = replace(PICTURE, conversion_error=LOCKED)
        said = f"which could not be converted: {LOCKED}"
    assert _content(workspace, "look", picture) == [
        PICTURE_BLOCK,
        {"type": "text", "text": f"look\nAttached file: {workspace}/.inbox/3/a.png (image/png), {said}"},
    ]


def test_a_line_s_files_are_named_with_their_outcomes_and_an_image_result_is_sent(workspace: Path) -> None:
    files = [replace(LINE_REPORT, converted=PICTURE), replace(REPORT, conversion_error=LOCKED)]
    unseen = [UnseenLine(role="user", content="see these", attachments=files)]
    turn_input = TurnInput(text="look", attachments=[], unseen=unseen)
    content = input_message(turn_input, uuid="u", workspace=workspace)["message"]["content"]
    named = [
        f"{workspace}/.inbox/3/d.pdf (application/pdf), converted to {workspace}/.inbox/3/a.png (image/png)",
        f"{workspace}/.inbox/3/b.pdf (application/pdf), which could not be converted: {LOCKED}",
    ]
    entry = json.dumps({"role": "user", "content": "see these", "attachments": named})
    assert content == [
        {"type": "text", "text": f"{UNSEEN_HEADING}\n{entry}"},
        PICTURE_BLOCK,
        {"type": "text", "text": "look"},
    ]
