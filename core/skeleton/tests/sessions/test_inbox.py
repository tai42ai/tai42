"""A turn's files written into its inbox: one file per attachment, whatever names they carry, its lines' among them.

A line's file the platform no longer holds, and a line's image for a kind that reads none, is left out with a log line,
the line's text standing; a line left with neither is not handed. A name longer than a file system takes is cut, its
ending and its number kept. A converted file's result is placed beside it, or its failure said on its attachment.
"""

from __future__ import annotations

import logging
import mimetypes
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedAttachment, UnseenLine
from tai42_contract.interactions import MediaKind, MediaNotFoundError
from tai42_contract.media_formats import ConversionLine

from tai42_skeleton.conversations.media_meta import ConversionOutcome, InboundMediaMeta
from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.media_formats import convert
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
        _held(sandbox), 3, ShapedInput(text="look", attachments=["m1", "m2", "m3"]), [], ()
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
    resolved = await inbox.resolve_attachments(
        _held(_Sandbox()), 3, ShapedInput(text="look", attachments=["m1", "m3"]), [], ()
    )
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

    resolved = await inbox.resolve_attachments(_held(sandbox), 4, shaped, [], ())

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

    resolved = await inbox.resolve_attachments(_held(_Sandbox()), 4, shaped, [], ())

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

    await inbox.resolve_attachments(_held(_Sandbox()), 4, shaped, [], ())

    assert reads == ["m1", "m2", "m3", "gone"]


async def test_a_line_s_file_no_longer_held_is_left_out_logged_its_text_standing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    shaped = ShapedInput(text="look", unseen=[ShapedLine(role="user", content="see this", attachments=["gone", "m3"])])

    with caplog.at_level(logging.WARNING, logger=inbox.__name__):
        resolved = await inbox.resolve_attachments(_held(_Sandbox()), 4, shaped, [], ())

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
        resolved = await inbox.resolve_attachments(_held(sandbox, kind="blind"), 4, shaped, [], ())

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
        resolved = await inbox.resolve_attachments(_held(_Sandbox(), kind=kind), 4, shaped, [], ())

    assert [[attachment.path for attachment in line.attachments] for line in resolved.unseen] == [[".inbox/4/m3"]]
    not_handed = [r.getMessage() for r in caplog.records if "is not handed" in r.getMessage()]
    assert not_handed == [
        "sessions: the assistant line of session s1's turn 4 has no text and no file left; it is not handed"
    ]


async def test_an_input_s_own_file_the_platform_does_not_hold_raises() -> None:
    with pytest.raises(MediaNotFoundError):
        await inbox.resolve_attachments(_held(_Sandbox()), 4, ShapedInput(attachments=["gone"]), [], ())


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

    resolved = await inbox.resolve_attachments(_held(sandbox), 3, ShapedInput(attachments=["l1", "l2"]), [], ())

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

    await inbox.resolve_attachments(_held(sandbox), 3, ShapedInput(attachments=["l1", "l2"]), [], ())

    names = [path.removeprefix(".inbox/3/") for path in sandbox.files]
    assert len(names) == 2
    assert max(len(name.encode()) for name in names) <= 255


_PDF = "application/pdf"
_TEXT = "text/plain"
_PNG = "image/png"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_TEXT_ID, _PNG_ID, _DOCX_ID = ("t" * 43, "p" * 43, "d" * 43)
_RESULTS = {
    _TEXT_ID: ServedMediaRecord(
        mime=_TEXT, data="caf\u00e9".encode(), kind=MediaKind.DOCUMENT, filename="document.txt", expires_in=60
    ),
    _PNG_ID: ServedMediaRecord(mime=_PNG, data=b"png", kind=MediaKind.IMAGE, filename="image.png", expires_in=60),
    _DOCX_ID: ServedMediaRecord(
        mime=_DOCX, data=b"docx", kind=MediaKind.DOCUMENT, filename="document.docx", expires_in=60
    ),
}


def _line(to_format: str, from_format: str = _PDF) -> ConversionLine:
    return ConversionLine(from_format=from_format, to_format=to_format)


def _result(media_id: str) -> ConversionOutcome:
    return ConversionOutcome(tool="reader", at=datetime.now(UTC), media_id=media_id)


def _failure(error: str) -> ConversionOutcome:
    return ConversionOutcome(tool="reader", at=datetime.now(UTC), error=error)


class _Files:
    """The stored files of a test, each with the outcomes on its record, and the results they name."""

    def __init__(self) -> None:
        self.media = dict(_RESULTS)
        self.records: dict[str, InboundMediaMeta] = {}
        self.reads: list[str] = []

    def add(
        self, media_id: str, filename: str, *, mime: str = _PDF, converted: dict[str, ConversionOutcome] | None = None
    ) -> None:
        data = media_id.encode()
        self.media[media_id] = ServedMediaRecord(
            mime=mime, data=data, kind=MediaKind.DOCUMENT, filename=filename, expires_in=60
        )
        self.records[media_id] = InboundMediaMeta(
            media_id=media_id,
            mime=mime,
            size=len(data),
            sha256="",
            filename=filename,
            kind=MediaKind.DOCUMENT,
            storage_path=media_id,
            pending=False,
            owner_channel_id="",
            owner_participant_identity="",
            converted=converted or {},
        )

    async def load(self, media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        self.reads.append(media_id)
        if media_id not in self.media:
            raise MediaNotFoundError("media not found")
        return self.media[media_id]

    async def get(self, media_id: str) -> InboundMediaMeta | None:
        return self.records.get(media_id)


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> _Files:
    stored = _Files()
    monkeypatch.setattr(inbox, "load_served_media", stored.load)
    monkeypatch.setattr(convert, "load_served_media", stored.load)
    monkeypatch.setattr(convert, "get_conversations_manager", lambda: SimpleNamespace(durable=True, media_meta=stored))
    return stored


async def test_a_result_is_placed_beside_its_file_with_the_ending_of_its_format(files: _Files) -> None:
    files.add("f1", "report.pdf", converted={_TEXT: _result(_TEXT_ID)})
    sandbox = _Sandbox()

    resolved = await inbox.resolve_attachments(
        _held(sandbox), 3, ShapedInput(attachments=["f1"]), [_line(_TEXT)], frozenset()
    )

    assert resolved.attachments == [
        ResolvedAttachment(
            path=".inbox/3/report.pdf",
            media_type=_PDF,
            kind=MediaKind.DOCUMENT,
            converted=ResolvedAttachment(path=".inbox/3/report.txt", media_type=_TEXT, kind=MediaKind.DOCUMENT),
        )
    ]
    assert sandbox.files == {".inbox/3/report.pdf": b"f1", ".inbox/3/report.txt": "caf\u00e9".encode()}
    assert files.reads == ["f1", _TEXT_ID]


async def test_a_result_s_ending_does_not_depend_on_the_host_s_table_of_types(
    files: _Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mimetypes, "guess_extension", mimetypes.MimeTypes().guess_extension)
    files.add("f1", "report.pdf", converted={_DOCX: _result(_DOCX_ID)})
    sandbox = _Sandbox()

    await inbox.resolve_attachments(_held(sandbox), 3, ShapedInput(attachments=["f1"]), [_line(_DOCX)], frozenset())

    assert sandbox.files == {".inbox/3/report.pdf": b"f1", ".inbox/3/report.docx": b"docx"}


async def test_a_result_whose_name_is_taken_is_numbered(files: _Files) -> None:
    files.add("f1", "report.txt", mime=_TEXT)
    files.add("f2", "report.pdf", converted={_TEXT: _result(_TEXT_ID)})
    sandbox = _Sandbox()

    resolved = await inbox.resolve_attachments(
        _held(sandbox), 3, ShapedInput(attachments=["f1", "f2"]), [_line(_TEXT)], frozenset()
    )

    first, second = resolved.attachments
    assert (first.path, first.converted) == (".inbox/3/report.txt", None)
    assert second.converted is not None
    assert second.converted.path == ".inbox/3/report-2.txt"
    assert sandbox.files[".inbox/3/report.txt"] == b"f1"


async def test_a_missed_line_s_file_has_its_result_beside_it(files: _Files) -> None:
    files.add("f1", "report.pdf", converted={_TEXT: _result(_TEXT_ID)})
    shaped = ShapedInput(text="look", unseen=[ShapedLine(role="user", content="", attachments=["f1"])])

    resolved = await inbox.resolve_attachments(_held(_Sandbox()), 3, shaped, [_line(_TEXT)], frozenset())

    (attachment,) = resolved.unseen[0].attachments
    assert attachment.converted is not None
    assert attachment.converted.path == ".inbox/3/report.txt"


async def test_a_failed_conversion_is_said_on_its_file_which_is_placed_alone(files: _Files) -> None:
    files.add("f1", "locked.pdf", converted={_TEXT: _failure("the file is locked")})
    files.add("f2", "report.pdf", converted={_TEXT: _result(_TEXT_ID)})
    sandbox = _Sandbox()

    resolved = await inbox.resolve_attachments(
        _held(sandbox), 3, ShapedInput(attachments=["f1", "f2"]), [_line(_TEXT)], frozenset()
    )

    failed, converted = resolved.attachments
    assert (failed.converted, failed.conversion_error) == (None, "the file is locked")
    assert converted.converted is not None
    assert converted.conversion_error is None
    assert sorted(sandbox.files) == [".inbox/3/locked.pdf", ".inbox/3/report.pdf", ".inbox/3/report.txt"]


@pytest.mark.parametrize(
    ("to_format", "path", "error"),
    [(_TEXT, None, "no text"), (_DOCX, ".inbox/3/report.docx", None)],
    ids=["the failure", "the result"],
)
async def test_the_outcome_placed_is_the_one_the_line_for_the_file_s_format_names(
    files: _Files, to_format: str, path: str | None, error: str | None
) -> None:
    files.add("f1", "report.pdf", converted={_TEXT: _failure("no text"), _DOCX: _result(_DOCX_ID)})
    lines = [_line(_PNG, from_format=_DOCX), _line(to_format)]

    resolved = await inbox.resolve_attachments(
        _held(_Sandbox()), 3, ShapedInput(attachments=["f1"]), lines, frozenset()
    )

    (attachment,) = resolved.attachments
    assert (attachment.converted.path if attachment.converted else None) == path
    assert attachment.conversion_error == error


@pytest.mark.parametrize("lines", [[], [_line(_TEXT, from_format=_DOCX)]], ids=["no line", "another format's"])
async def test_a_file_no_line_names_is_placed_alone_whatever_result_it_holds(
    files: _Files, lines: list[ConversionLine]
) -> None:
    files.add("f1", "report.pdf", converted={_TEXT: _result(_TEXT_ID)})
    sandbox = _Sandbox()

    resolved = await inbox.resolve_attachments(_held(sandbox), 3, ShapedInput(attachments=["f1"]), lines, frozenset())

    assert resolved.attachments == [
        ResolvedAttachment(path=".inbox/3/report.pdf", media_type=_PDF, kind=MediaKind.DOCUMENT)
    ]
    assert list(sandbox.files) == [".inbox/3/report.pdf"]


async def test_a_result_that_is_a_picture_is_placed_for_a_kind_that_reads_pictures(files: _Files) -> None:
    files.add("f1", "report.pdf", converted={_PNG: _result(_PNG_ID)})
    sandbox = _Sandbox()

    resolved = await inbox.resolve_attachments(
        _held(sandbox), 3, ShapedInput(attachments=["f1"]), [_line(_PNG)], frozenset()
    )

    assert resolved.attachments[0].converted == ResolvedAttachment(
        path=".inbox/3/report.png", media_type=_PNG, kind=MediaKind.IMAGE
    )
    assert sandbox.files[".inbox/3/report.png"] == b"png"


async def test_a_result_that_is_a_picture_is_left_out_logged_for_a_kind_that_reads_none(
    files: _Files, caplog: pytest.LogCaptureFixture
) -> None:
    files.add("f1", "report.pdf", converted={_PNG: _result(_PNG_ID)})
    sandbox = _Sandbox()

    with caplog.at_level(logging.WARNING, logger=inbox.__name__):
        resolved = await inbox.resolve_attachments(
            _held(sandbox, kind="blind"), 3, ShapedInput(attachments=["f1"]), [_line(_PNG)], frozenset()
        )

    assert resolved.attachments == [
        ResolvedAttachment(path=".inbox/3/report.pdf", media_type=_PDF, kind=MediaKind.DOCUMENT)
    ]
    assert list(sandbox.files) == [".inbox/3/report.pdf"]
    assert "the conversion result of media f1 is an image the session's kind reads not" in caplog.text


async def test_a_gone_file_is_met_at_its_placing_as_without_lines(files: _Files) -> None:
    lines, gone = [_line(_TEXT)], frozenset({"gone"})
    shaped = ShapedInput(text="look", unseen=[ShapedLine(role="user", content="see this", attachments=["gone"])])

    resolved = await inbox.resolve_attachments(_held(_Sandbox()), 3, shaped, lines, gone)

    assert resolved.unseen == [UnseenLine(role="user", content="see this")]
    with pytest.raises(MediaNotFoundError):
        await inbox.resolve_attachments(_held(_Sandbox()), 3, ShapedInput(attachments=["gone"]), lines, gone)
