"""A turn's files written into its inbox: one file per attachment, whatever names they carry, its lines' among them.

A line's file the platform no longer holds, and a line's image for a kind that reads none, is left out with a log line,
the line's text standing; a line left with neither is not handed. A name longer than a file system takes is cut, its
ending and its number kept.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedAttachment, UnseenLine
from tai42_contract.interactions import MediaKind, MediaNotFoundError

from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.sessions.actor import inbox
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine

_MEDIA = {
    media_id: ServedMediaRecord(mime=mime, data=data, kind=kind, filename=filename, expires_in=60)
    for media_id, mime, kind, data, filename in (
        ("m1", "image/jpeg", MediaKind.IMAGE, b"first", "image.jpg"),
        ("m2", "image/jpeg", MediaKind.IMAGE, b"second", "image.jpg"),
        ("m3", "application/pdf", MediaKind.DOCUMENT, b"third", None),
    )
}


class _Sandbox:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def put_file(self, path: str, data: bytes) -> None:
        self.files[path] = data


@pytest.fixture(autouse=True)
def _stored_media(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        if media_id not in _MEDIA:
            raise MediaNotFoundError("media not found")
        return _MEDIA[media_id]

    monkeypatch.setattr(inbox, "load_served_media", load)
    monkeypatch.setattr(inbox, "kind_reads_images", lambda name: name == "sees")


def _held(sandbox: _Sandbox, *, kind: str = "sees") -> Any:
    return SimpleNamespace(session_id="s1", sandbox=sandbox, record=SimpleNamespace(kind=kind))


async def test_two_attachments_of_one_name_are_two_files_each_with_its_own_bytes() -> None:
    sandbox = _Sandbox()
    resolved = await inbox.resolve_attachments(
        _held(sandbox), 3, ShapedInput(text="look", attachments=["m1", "m2", "m3"])
    )
    paths = [attachment.path for attachment in resolved.attachments]
    assert paths == [".inbox/3/image.jpg", ".inbox/3/image-2.jpg", ".inbox/3/m3"]
    assert [sandbox.files[path] for path in paths] == [b"first", b"second", b"third"]
    assert [attachment.media_type for attachment in resolved.attachments] == [
        "image/jpeg",
        "image/jpeg",
        "application/pdf",
    ]


async def test_the_input_carries_its_turn_and_each_attachment_its_platform_media_kind() -> None:
    resolved = await inbox.resolve_attachments(_held(_Sandbox()), 3, ShapedInput(text="look", attachments=["m1", "m3"]))
    assert resolved.turn == 3
    assert [attachment.kind for attachment in resolved.attachments] == [MediaKind.IMAGE, MediaKind.DOCUMENT]


async def test_a_line_s_file_is_placed_in_the_turn_s_inbox_with_its_path_type_and_kind() -> None:
    sandbox = _Sandbox()
    shaped = ShapedInput(
        text="look",
        attachments=["m1"],
        unseen=[
            ShapedLine(role="user", content="the report", attachments=["m3"]),
            ShapedLine(role="assistant", content="ok"),
        ],
    )

    resolved = await inbox.resolve_attachments(_held(sandbox), 4, shaped)

    assert resolved.unseen == [
        UnseenLine(
            role="user",
            content="the report",
            attachments=[ResolvedAttachment(path=".inbox/4/m3", media_type="application/pdf", kind=MediaKind.DOCUMENT)],
        ),
        UnseenLine(role="assistant", content="ok"),
    ]
    assert sandbox.files[".inbox/4/m3"] == b"third"


async def test_a_line_s_file_shares_the_turn_s_names_with_the_input_s() -> None:
    shaped = ShapedInput(attachments=["m1"], unseen=[ShapedLine(role="user", content="", attachments=["m2"])])

    resolved = await inbox.resolve_attachments(_held(_Sandbox()), 4, shaped)

    assert [attachment.path for attachment in resolved.attachments] == [".inbox/4/image.jpg"]
    assert [attachment.path for attachment in resolved.unseen[0].attachments] == [".inbox/4/image-2.jpg"]


async def test_each_file_of_the_input_and_its_lines_is_one_read_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []
    load = inbox.load_served_media

    async def counted(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        reads.append(media_id)
        return await load(media_id, max_bytes=max_bytes)

    monkeypatch.setattr(inbox, "load_served_media", counted)
    shaped = ShapedInput(
        attachments=["m1"],
        unseen=[
            ShapedLine(role="user", content="two files", attachments=["m2", "m3"]),
            ShapedLine(role="user", content="a file gone", attachments=["gone"]),
            ShapedLine(role="assistant", content="no file"),
        ],
    )

    await inbox.resolve_attachments(_held(_Sandbox()), 4, shaped)

    assert reads == ["m1", "m2", "m3", "gone"]


async def test_a_line_s_file_no_longer_held_is_left_out_logged_its_text_standing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    shaped = ShapedInput(text="look", unseen=[ShapedLine(role="user", content="see this", attachments=["gone", "m3"])])

    with caplog.at_level(logging.WARNING, logger=inbox.__name__):
        resolved = await inbox.resolve_attachments(_held(_Sandbox()), 4, shaped)

    (line,) = resolved.unseen
    assert line.content == "see this"
    assert [attachment.path for attachment in line.attachments] == [".inbox/4/m3"]
    assert "media gone of a thread line is no longer held" in caplog.text


async def test_a_line_s_image_for_a_kind_that_reads_none_is_left_out_logged_its_text_standing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sandbox = _Sandbox()
    shaped = ShapedInput(text="look", unseen=[ShapedLine(role="user", content="a photo", attachments=["m1", "m3"])])

    with caplog.at_level(logging.WARNING, logger=inbox.__name__):
        resolved = await inbox.resolve_attachments(_held(sandbox, kind="blind"), 4, shaped)

    (line,) = resolved.unseen
    assert line.content == "a photo"
    assert [attachment.kind for attachment in line.attachments] == [MediaKind.DOCUMENT]
    assert list(sandbox.files) == [".inbox/4/m3"]
    assert "media m1 of a thread line is an image the session's kind reads not" in caplog.text


@pytest.mark.parametrize(("media_id", "kind"), [("m1", "blind"), ("gone", "sees")], ids=["image not read", "gone"])
async def test_a_line_with_no_text_left_with_no_file_is_not_handed_logged(
    caplog: pytest.LogCaptureFixture, media_id: str, kind: str
) -> None:
    shaped = ShapedInput(
        text="look",
        unseen=[
            ShapedLine(role="assistant", content="", attachments=[media_id]),
            ShapedLine(role="assistant", content="", attachments=[media_id, "m3"]),
        ],
    )

    with caplog.at_level(logging.WARNING, logger=inbox.__name__):
        resolved = await inbox.resolve_attachments(_held(_Sandbox(), kind=kind), 4, shaped)

    assert [[attachment.path for attachment in line.attachments] for line in resolved.unseen] == [[".inbox/4/m3"]]
    not_handed = [r.getMessage() for r in caplog.records if "is not handed" in r.getMessage()]
    assert not_handed == [
        "sessions: the assistant line of session s1's turn 4 has no text and no file left; it is not handed"
    ]


async def test_an_input_s_own_file_the_platform_does_not_hold_raises() -> None:
    with pytest.raises(MediaNotFoundError):
        await inbox.resolve_attachments(_held(_Sandbox()), 4, ShapedInput(attachments=["gone"]))


@pytest.mark.parametrize("letter", ["\u05d0", "\u20ac", "a"], ids=["two bytes", "three bytes", "one byte"])
async def test_a_name_past_255_bytes_is_cut_to_whole_characters_its_ending_and_its_number_kept(
    monkeypatch: pytest.MonkeyPatch, letter: str
) -> None:
    long = {
        media_id: ServedMediaRecord(
            mime="application/pdf",
            data=media_id.encode(),
            kind=MediaKind.DOCUMENT,
            filename=f"{letter * 300}{ending}",
            expires_in=60,
        )
        for media_id, ending in (("l1", "x.pdf"), ("l2", "y.pdf"))
    }

    async def load(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        return long[media_id]

    monkeypatch.setattr(inbox, "load_served_media", load)
    sandbox = _Sandbox()

    resolved = await inbox.resolve_attachments(_held(sandbox), 3, ShapedInput(attachments=["l1", "l2"]))

    first, second = (attachment.path.removeprefix(".inbox/3/") for attachment in resolved.attachments)
    size = len(letter.encode())
    assert first == letter * ((255 - len(".pdf")) // size) + ".pdf"
    assert second == letter * ((255 - len("-2.pdf")) // size) + "-2.pdf"
    assert sorted(sandbox.files.values()) == [b"l1", b"l2"]


async def test_a_name_whose_ending_alone_passes_255_bytes_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        return ServedMediaRecord(
            mime="text/plain", data=b"x", kind=MediaKind.DOCUMENT, filename="a." + "b" * 300, expires_in=60
        )

    monkeypatch.setattr(inbox, "load_served_media", load)
    sandbox = _Sandbox()

    await inbox.resolve_attachments(_held(sandbox), 3, ShapedInput(attachments=["l1", "l2"]))

    names = [path.removeprefix(".inbox/3/") for path in sandbox.files]
    assert len(names) == 2
    assert max(len(name.encode()) for name in names) <= 255
