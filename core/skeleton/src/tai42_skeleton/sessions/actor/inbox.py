"""A turn's attachments resolved into the workspace's inbox, ``.inbox/<turn>/``, before the kind's ``turn``."""

from __future__ import annotations

from pathlib import PurePosixPath

from tai42_contract.agent_kinds import ResolvedAttachment, ResolvedInput
from tai42_contract.sessions import SessionInput

from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.sessions.actor.held import HeldSession

#: The workspace directory each turn's attachments are written under.
INBOX = ".inbox"


def _unique_name(name: str, taken: set[str]) -> str:
    unique = name
    pure = PurePosixPath(name)
    number = 1
    while unique in taken:
        number += 1
        unique = f"{pure.stem}-{number}{pure.suffix}"
    taken.add(unique)
    return unique


async def resolve_attachments(held: HeldSession, turn: int, body: SessionInput) -> ResolvedInput:
    """The input as ``turn`` receives it: each attachment's bytes written into the inbox, with its media type and kind.

    Each attachment is its own file: one whose name an earlier one of the turn took is numbered.
    """
    if held.sandbox is None:
        raise RuntimeError(f"session {held.session_id} has no compute up for turn {turn}")
    attachments: list[ResolvedAttachment] = []
    taken: set[str] = set()
    for media_id in body.attachments:
        media = await load_served_media(media_id, max_bytes=None)
        name = _unique_name(PurePosixPath(media.filename or media_id).name or media_id, taken)
        path = f"{INBOX}/{turn}/{name}"
        await held.sandbox.put_file(path, media.data)
        attachments.append(ResolvedAttachment(path=path, media_type=media.mime, kind=media.kind))
    return ResolvedInput(turn=turn, text=body.text, attachments=attachments)


__all__ = ["INBOX", "resolve_attachments"]
