"""A turn's files placed in its workspace inbox, ``.inbox/<turn>/``, before the kind's ``turn``: its input's, lines'."""

from __future__ import annotations

import logging
from pathlib import PurePosixPath

from tai42_contract.agent_kinds import ResolvedAttachment, ResolvedInput, UnseenLine
from tai42_contract.interactions import MediaKind, MediaNotFoundError

from tai42_skeleton.interactions.served_media import load_served_media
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


class _TurnInbox:
    """The inbox directory of one turn: each file its own, one whose name an earlier one of the turn took numbered."""

    def __init__(self, held: HeldSession, turn: int) -> None:
        if held.sandbox is None:
            raise RuntimeError(f"session {held.session_id} has no compute up for turn {turn}")
        self._sandbox = held.sandbox
        self._turn = turn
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
        return await self._write(media_id, media.filename, media.data, media.mime, media.kind)

    async def place_line_file(self, media_id: str, *, reads_images: bool) -> ResolvedAttachment | None:
        """Write a line's file into the inbox; ``None``, logged, for a media no longer held or an image not read."""
        try:
            media = await load_served_media(media_id, max_bytes=None)
        except MediaNotFoundError:
            logger.warning(
                "sessions: media %s of a thread line is no longer held; it is left out of the line", media_id
            )
            return None
        if media.kind is MediaKind.IMAGE and not reads_images:
            logger.warning(
                "sessions: media %s of a thread line is an image the session's kind reads not; it is left out of "
                "the line",
                media_id,
            )
            return None
        return await self._write(media_id, media.filename, media.data, media.mime, media.kind)

    async def _write(
        self, media_id: str, filename: str | None, data: bytes, mime: str, kind: MediaKind
    ) -> ResolvedAttachment:
        name = self._unique_name(PurePosixPath(filename or media_id).name or media_id)
        path = f"{INBOX}/{self._turn}/{name}"
        await self._sandbox.put_file(path, data)
        return ResolvedAttachment(path=path, media_type=mime, kind=kind)


async def _placed_line(inbox: _TurnInbox, line: ShapedLine, *, reads_images: bool) -> UnseenLine | None:
    """The line with its files placed; ``None`` where it is left with neither text nor file."""
    attachments = [
        placed
        for media_id in line.attachments
        if (placed := await inbox.place_line_file(media_id, reads_images=reads_images)) is not None
    ]
    if not line.content and not attachments:
        return None
    return UnseenLine(role=line.role, content=line.content, attachments=attachments)


async def resolve_attachments(held: HeldSession, turn: int, shaped: ShapedInput) -> ResolvedInput:
    """The input as ``turn`` receives it: its files and its lines' files written into the inbox, each with its kind.

    An input's file the platform does not hold raises. A line's file it no longer holds, and a line's image for a kind
    that reads none, is left out with a log line, the line's text standing; a line left with neither text nor file
    is not handed, logged.
    """
    inbox = _TurnInbox(held, turn)
    attachments = [await inbox.place(media_id) for media_id in shaped.attachments]
    reads_images = kind_reads_images(held.record.kind)
    unseen: list[UnseenLine] = []
    for line in shaped.unseen:
        placed = await _placed_line(inbox, line, reads_images=reads_images)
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
