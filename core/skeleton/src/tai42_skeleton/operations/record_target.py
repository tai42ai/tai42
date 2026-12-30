"""What a schedule's or a hook's write checks of its target and its stored input, and the stored input's media.

A ``session`` target names a session of the record's owner; an ``agent`` target a template the owner may use, which is
enabled. A stored input is one the input act would take for a session of the target's kind, its media taken by the
media claim rule for the record, a record kind that claims media under its kind and its name: claimed before the write,
the claims the write made dropped where it is refused or fails, its record's claims settled once it is written, so a
pending upload of the owner takes the record's life. A media the record held and no longer names is marked before the
write and made due once it landed; where that fails the mark has it removed later, and a media the record still names
stays. Each refusal names its member under ``field``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from typing import Literal

from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.errors import OperationError
from tai42_contract.ownership import OwnershipAct
from tai42_contract.sessions import SessionInput, SessionOriginKind

from tai42_skeleton.interactions.media_claims import keep_named_media, let_go_owned_media, release_owned_media
from tai42_skeleton.interactions.record_media_claims import (
    RecordClaims,
    claim_record_media,
    drop_record_claims,
    settle_record_claims,
)
from tai42_skeleton.operations.conversations.target_reference import owned_session_target
from tai42_skeleton.sessions.input_admission import refuse_empty_input
from tai42_skeleton.sessions.input_media import refuse_unread_attachments
from tai42_skeleton.sessions.template_reach import template_reached_by
from tai42_skeleton.sessions.template_store import agent_template_store

logger = logging.getLogger(__name__)


@contextmanager
def _refused_under(field: str) -> Iterator[None]:
    """Name ``field`` on an operation refusal raised in the block that names no member yet."""
    try:
        yield
    except OperationError as exc:
        exc.extra.setdefault("field", field)
        raise


async def checked_record_target(target_kind: Literal["session", "agent"], target_name: str, *, owner: str) -> str:
    """The kind of session a record's fires at the target reach, once the target is ``owner``'s to fire at."""
    with _refused_under("target_name"):
        if target_kind == "session":
            return (await owned_session_target(target_name, owner)).kind
        await template_reached_by(owner, target_name, OwnershipAct.USE)
        _, body = await agent_template_store().active(target_name)
        return body.kind


async def claim_record_input(
    record_kind: SessionOriginKind, record_name: str, session_kind: str, stored_input: SessionInput, *, owner: str
) -> RecordClaims:
    """Refuse a stored input no input act would take for a session of ``session_kind``; claim its media for the record.

    Returns the record's claims, to settle once the record is written; where it is not, :func:`drop_record_input`
    drops those the write made.
    """
    with _refused_under("input"):
        refuse_empty_input(stored_input)
        await refuse_unread_attachments(session_kind, stored_input.attachments)
        return await claim_record_media(record_kind, record_name, stored_input.attachments, principal=owner)


async def drop_record_input(record_kind: SessionOriginKind, record_name: str, claims: RecordClaims) -> None:
    """Drop the claims the record's write made: the record was not written."""
    await drop_record_claims(record_kind, record_name, claims)


def media_let_go(held: Sequence[str], named: Sequence[str]) -> tuple[str, ...]:
    """The media of ``held`` that ``named``, what the record's written input names, no longer holds."""
    return tuple(media_id for media_id in held if media_id not in named)


async def mark_media_let_go(record_kind: SessionOriginKind, record_name: str, let_go: Sequence[str]) -> None:
    """Mark each media the record's coming write lets go, so it is removed later whatever fails after the write."""
    for media_id in let_go:
        await let_go_owned_media(media_id, kind=record_kind, record_id=record_name)


async def release_media_let_go(record_kind: SessionOriginKind, record_name: str, let_go: Sequence[str]) -> None:
    """Make each media the record's landed write let go due now; one that fails is logged and the write stands."""
    for media_id in let_go:
        try:
            await release_owned_media(media_id, kind=record_kind, record_id=record_name)
        except Exception:
            # The write landed and the media is marked: the reaper removes it at its mark's horizon.
            logger.exception(
                "media: the %s %s let media %s go; making it due now failed", record_kind, record_name, media_id
            )


async def keep_media_let_go(record_kind: SessionOriginKind, record_name: str, let_go: Sequence[str]) -> None:
    """After a write that failed, take back the mark of each media the record still names."""
    for media_id in let_go:
        try:
            await keep_named_media(media_id)
        except Exception:
            # The mark stands: the reaper asks the record at the mark's horizon and keeps a media it names.
            logger.exception(
                "media: the write of the %s %s failed; taking back its mark on media %s failed",
                record_kind,
                record_name,
                media_id,
            )


@asynccontextmanager
async def record_media_let_go(
    record_kind: SessionOriginKind, record_name: str, held: Sequence[str], named: Sequence[str]
) -> AsyncIterator[None]:
    """Let go of the media of ``held`` that ``named`` no longer holds, while the block writes or deletes the record.

    Each is marked before the block. Once the block returns the record's write is landed and nothing here fails it.
    """
    let_go = media_let_go(held, named)
    try:
        await mark_media_let_go(record_kind, record_name, let_go)
        yield
    except BaseException:
        await keep_media_let_go(record_kind, record_name, let_go)
        raise
    await release_media_let_go(record_kind, record_name, let_go)


@asynccontextmanager
async def record_input_written(
    record_kind: SessionOriginKind,
    record_name: str,
    target_kind: ConversationTargetKind,
    target_name: str,
    stored_input: SessionInput | None,
    *,
    owner: str,
    held: Sequence[str],
) -> AsyncIterator[None]:
    """Check the record's target and stored input, claiming its media for the record, while the block writes the record.

    A ``tool`` target is checked by its own write. Where the block raises, the claims the write made are dropped; where
    it returns, the record's claims are settled and the media of ``held``, what the record's previous definition held,
    the stored input no longer names are let go (:func:`record_media_let_go`).
    """
    claims = RecordClaims()
    if target_kind != "tool":
        session_kind = await checked_record_target(target_kind, target_name, owner=owner)
        if stored_input is not None:
            claims = await claim_record_input(record_kind, record_name, session_kind, stored_input, owner=owner)
    named = [] if stored_input is None else stored_input.attachments
    try:
        async with record_media_let_go(record_kind, record_name, held, named):
            yield
    except BaseException:
        await drop_record_input(record_kind, record_name, claims)
        raise
    await settle_record_claims(record_kind, record_name, claims)


__all__ = [
    "checked_record_target",
    "claim_record_input",
    "drop_record_input",
    "keep_media_let_go",
    "mark_media_let_go",
    "media_let_go",
    "record_input_written",
    "record_media_let_go",
    "release_media_let_go",
]
