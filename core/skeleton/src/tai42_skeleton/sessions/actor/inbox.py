"""A turn's files placed in its workspace inbox, ``.inbox/<turn>/``, before the kind's ``turn``: its input's, lines'.

A file's conversion result is placed beside it, a file of its own.
"""

from __future__ import annotations

import logging
import mimetypes
from collections.abc import Collection, Sequence
from pathlib import PurePosixPath

import filetype
from tai42_contract.agent_kinds import ResolvedAttachment, ResolvedInput, UnseenLine
from tai42_contract.interactions import ConvertedMedia, MediaKind, MediaNotFoundError
from tai42_contract.media_formats import ConversionLine

from tai42_skeleton.interactions.served_media import ServedMediaRecord, load_served_media
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.media_formats.convert import converted_media
from tai42_skeleton.media_formats.formats import TEXT_FORMAT
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.kind_registry import kind_reads_images

logger = logging.getLogger(__name__)

#: The workspace directory each turn's attachments are written under.
INBOX = ".inbox"

#: The longest file name a file system takes, in bytes of UTF-8.
_NAME_MAX_BYTES = 255


def _cut(text: str, size: int) -> str:
    """``text`` cut to its whole characters within ``size`` bytes of UTF-8."""
    return text.encode()[:size].decode(errors="ignore")


def _fitted_name(stem: str, ending: str) -> str:
    """``stem`` and ``ending`` as one file name, the stem cut where the name is too long; a longer ending is cut too."""
    ending = _cut(ending, _NAME_MAX_BYTES - 1)
    return _cut(stem, _NAME_MAX_BYTES - len(ending.encode())) + ending


def _format_ending(media_format: str) -> str:
    """The file ending of ``media_format``, its dot included; empty for a type that has none known."""
    # ``mimetypes`` knows the office and most audio types only by a table of the host, and ``filetype`` no text type.
    known = filetype.get_type(mime=media_format)
    return f".{known.extension}" if known is not None else mimetypes.guess_extension(media_format) or ""


class _TurnInbox:
    """The inbox directory of one turn: each file its own, one whose name an earlier one of the turn took numbered.

    A file's outcome is the one the line of ``lines`` for its format names; ``gone`` holds the ids the turn's
    conversion found gone.
    """

    def __init__(self, held: HeldSession, turn: int, lines: Sequence[ConversionLine], gone: Collection[str]) -> None:
        if held.sandbox is None:
            raise RuntimeError(f"session {held.session_id} has no compute up for turn {turn}")
        self._sandbox = held.sandbox
        self._turn = turn
        self._lines = lines
        self._gone = gone
        self._reads_images = kind_reads_images(held.record.kind)
        self._taken: set[str] = set()

    def _unique_name(self, name: str) -> str:
        pure = PurePosixPath(name)
        unique = _fitted_name(pure.stem, pure.suffix)
        number = 1
        while unique in self._taken:
            number += 1
            unique = _fitted_name(pure.stem, f"-{number}{pure.suffix}")
        self._taken.add(unique)
        return unique

    async def place(self, media_id: str) -> ResolvedAttachment:
        """Write ``media_id``'s bytes into the inbox; a media the platform does not hold raises."""
        media = await load_served_media(media_id, max_bytes=None)
        return await self._place_media(media_id, media)

    async def place_line_file(self, media_id: str) -> ResolvedAttachment | None:
        """Write a line's file into the inbox; ``None``, logged, for a media no longer held or an image not read."""
        try:
            media = await load_served_media(media_id, max_bytes=None)
        except MediaNotFoundError:
            logger.warning(
                "sessions: media %s of a thread line is no longer held; it is left out of the line", media_id
            )
            return None
        if media.kind is MediaKind.IMAGE and not self._reads_images:
            logger.warning(
                "sessions: media %s of a thread line is an image the session's kind reads not; it is left out of "
                "the line",
                media_id,
            )
            return None
        return await self._place_media(media_id, media)

    async def _place_media(self, media_id: str, media: ServedMediaRecord) -> ResolvedAttachment:
        """Write the file and, beside it, its conversion result; a failed conversion is said on the attachment."""
        path = await self._write(PurePosixPath(media.filename or media_id).name or media_id, media.data)
        outcome = await converted_media(media_id, self._lines, self._gone)
        return ResolvedAttachment(
            path=path,
            media_type=media.mime,
            kind=media.kind,
            converted=None if outcome is None else await self._place_result(media_id, path, outcome),
            conversion_error=None if outcome is None else outcome.error,
        )

    async def _place_result(self, media_id: str, path: str, outcome: ConvertedMedia) -> ResolvedAttachment | None:
        """Write the result, named after its file at ``path``; ``None`` for a failure or, logged, an image not read."""
        if outcome.url is None:
            return None
        if outcome.text is not None:
            data, mime, kind = outcome.text.encode(), TEXT_FORMAT, MediaKind.DOCUMENT
        else:
            result_id = deployment_media_id(outcome.url)
            if result_id is None:
                raise RuntimeError(f"the conversion result of media {media_id} is no media of this deployment")
            result = await load_served_media(result_id, max_bytes=None)
            data, mime, kind = result.data, result.mime, result.kind
        if kind is MediaKind.IMAGE and not self._reads_images:
            logger.warning(
                "sessions: the conversion result of media %s is an image the session's kind reads not; it is left out",
                media_id,
            )
            return None
        placed = await self._write(f"{PurePosixPath(path).stem}{_format_ending(mime)}", data)
        return ResolvedAttachment(path=placed, media_type=mime, kind=kind)

    async def _write(self, name: str, data: bytes) -> str:
        """Write ``data`` under ``name``, numbered where it is taken; the file's path."""
        path = f"{INBOX}/{self._turn}/{self._unique_name(name)}"
        await self._sandbox.put_file(path, data)
        return path


async def _placed_line(inbox: _TurnInbox, line: ShapedLine) -> UnseenLine | None:
    """The line with its files placed; ``None`` where it is left with neither text nor file."""
    attachments = [
        placed for media_id in line.attachments if (placed := await inbox.place_line_file(media_id)) is not None
    ]
    if not line.content and not attachments:
        return None
    return UnseenLine(role=line.role, content=line.content, attachments=attachments)


async def resolve_attachments(
    held: HeldSession, turn: int, shaped: ShapedInput, lines: Sequence[ConversionLine], gone: Collection[str]
) -> ResolvedInput:
    """The input as ``turn`` receives it: its files and its lines' files written into the inbox, each with its kind.

    An input's file the platform does not hold raises. A line's file it no longer holds, and a line's image for a kind
    that reads none, is left out with a log line, the line's text standing; a line left with neither text nor file
    is not handed, logged.

    ``lines`` are the turn's conversion lines and ``gone`` what
    :func:`~tai42_skeleton.media_formats.convert.convert_files` answered for them. A file one of them names the format
    of has its result placed beside it, an image for a kind that reads none left out with a log line, or the failure's
    text on its attachment.
    """
    inbox = _TurnInbox(held, turn, lines, gone)
    attachments = [await inbox.place(media_id) for media_id in shaped.attachments]
    unseen: list[UnseenLine] = []
    for line in shaped.unseen:
        placed = await _placed_line(inbox, line)
        if placed is None:
            logger.warning(
                "sessions: the %s line of session %s's turn %s has no text and no file left; it is not handed",
                line.role,
                held.session_id,
                turn,
            )
        else:
            unseen.append(placed)
    return ResolvedInput(turn=turn, text=shaped.text, attachments=attachments, unseen=unseen)


__all__ = ["INBOX", "resolve_attachments"]
