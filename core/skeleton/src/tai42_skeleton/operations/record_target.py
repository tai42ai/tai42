"""What a schedule's or a hook's write checks of its target and its stored input, and the stored input's media.

A ``session`` target names a session of the record's owner; an ``agent`` target a template the owner may use, which is
enabled. A stored input is one the input act would take for a session of the target's kind, its media taken by the
media claim rule for the record, a record kind that claims media under its kind and its name: claimed before the write,
dropped where the write is refused or fails, settled once it is written, so a pending upload of the owner takes the
record's life; a media the record no longer names once written is released. Each refusal names its member under
``field``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from typing import Literal

from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.errors import OperationError
from tai42_contract.ownership import OwnershipAct
from tai42_contract.sessions import SessionInput, SessionOriginKind

from tai42_skeleton.interactions.media_claims import release_owned_media
from tai42_skeleton.operations.conversations.target_reference import owned_session_target
from tai42_skeleton.sessions.input_admission import refuse_empty_input
from tai42_skeleton.sessions.input_media import claim_record_media, drop_record_claims, settle_record_claims
from tai42_skeleton.sessions.template_reach import template_reached_by
from tai42_skeleton.sessions.template_store import agent_template_store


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
) -> list[str]:
    """Refuse a stored input no input act would take for a session of ``session_kind``; claim its media for the record.

    Returns the media the claims took, which :func:`settle_record_input` settles once the record is written; where it
    is not, :func:`drop_record_input` drops the claims.
    """
    with _refused_under("input"):
        refuse_empty_input(stored_input)
        return await claim_record_media(
            session_kind, record_kind, record_name, stored_input.attachments, principal=owner
        )


async def drop_record_input(record_kind: SessionOriginKind, record_name: str, stored_input: SessionInput) -> None:
    """Drop the record's claims on ``stored_input``'s media: the record was not written."""
    await drop_record_claims(record_kind, record_name, stored_input.attachments)


async def settle_record_input(
    record_kind: SessionOriginKind,
    record_name: str,
    claimed: Sequence[str],
    held: Sequence[str],
    named: Sequence[str],
) -> None:
    """Settle the written record's ``claimed`` media, then release those of ``held`` that ``named`` no longer holds."""
    await settle_record_claims(record_kind, record_name, claimed)
    await release_unnamed_record_media(record_kind, record_name, held, named)


async def release_unnamed_record_media(
    record_kind: SessionOriginKind, record_name: str, held: Sequence[str], named: Sequence[str]
) -> None:
    """Release the media of ``held`` that ``named``, what the record's stored input names now, no longer holds."""
    for media_id in held:
        if media_id not in named:
            await release_owned_media(media_id, kind=record_kind, record_id=record_name)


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

    A ``tool`` target is checked by its own write. Where the block raises, the claims are dropped; where it returns,
    they are settled and the media of ``held``, what the record's previous definition held, the stored input no longer
    names are released.
    """
    claimed: list[str] = []
    if target_kind != "tool":
        session_kind = await checked_record_target(target_kind, target_name, owner=owner)
        if stored_input is not None:
            claimed = await claim_record_input(record_kind, record_name, session_kind, stored_input, owner=owner)
    try:
        yield
    except BaseException:
        if stored_input is not None:
            await drop_record_input(record_kind, record_name, stored_input)
        raise
    named = [] if stored_input is None else stored_input.attachments
    await settle_record_input(record_kind, record_name, claimed, held, named)


__all__ = [
    "checked_record_target",
    "claim_record_input",
    "drop_record_input",
    "record_input_written",
    "release_unnamed_record_media",
    "settle_record_input",
]
