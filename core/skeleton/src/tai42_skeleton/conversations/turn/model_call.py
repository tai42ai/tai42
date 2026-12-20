"""A route's model-call target: the arguments the route fills on it and the hand-over of the turn's lines.

A tool target whose tool declares the run kind ``model-call`` (read as the dispatch reads it, a preset's from its base
tool's) runs as every tool target's turn, with two things of its own. The route fills, of the target's exposed
arguments, those the model call's face declares: with no start program its start input is ``{input: {text,
attachments, unseen}}``, and its ``thread`` is the address's thread on the route, set after the start program and the
binding; where the platform fills it, the checkpoint thread the turn is kept in is recorded on the address's thread
before the dispatch, for the thread's end to reach. And the turn's lines are stamped handed on the route's record of
the message as the last step before the dispatch; the stamp stands only where the call marked the turn's hand-over
receipt as its write of them landed.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from tai42_contract.conversations import HandOverReceipt, reset_hand_over_receipt, set_hand_over_receipt
from tai42_contract.interactions import MediaKind
from tai42_kit.interactions.door_contract import DOOR_START_DEFAULT

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.target_validators import runs_model_call
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.hand_over import hand_turn, take_back_turn
from tai42_skeleton.conversations.turn.route_identity import route_turn_principal
from tai42_skeleton.interactions.served_reference import deployment_media_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tai42_contract.conversations import ConversationRoute
    from tai42_contract.interactions import MediaItem

    from tai42_skeleton.conversations.models import ConversationRecord
    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

#: The model call's face: the argument it takes its input under and the one it takes its thread under.
MODEL_CALL_INPUT: Final = "input"
MODEL_CALL_THREAD: Final = "thread"

THREAD_OWNED_REFUSAL: Final = "start_expr must not set thread: the route owns it"


class ModelCallInputError(ValueError):
    """The route cannot fill the model call's input: a start input that sets ``thread``, or a file it does not take."""


@dataclass(frozen=True, slots=True)
class ModelCallFace:
    """Which of the model call's arguments the route's target still exposes."""

    input: bool
    thread: bool


async def model_call_face(target_name: str) -> ModelCallFace | None:
    """The model call's arguments ``target_name`` exposes; ``None`` where its tool does not declare ``model-call``."""
    if not await runs_model_call(target_name):
        return None
    tool = await accessors._tools().get_tool(target_name)
    properties = cast("dict[str, object]", tool.parameters.get("properties") or {})
    return ModelCallFace(input=MODEL_CALL_INPUT in properties, thread=MODEL_CALL_THREAD in properties)


def _attachment(item: MediaItem) -> str | dict[str, str]:
    """``item`` as the model call takes it: a medium the platform serves by its id, any other image by its URL.

    Any other file, or a link, raises :class:`ModelCallInputError`.
    """
    media_id = deployment_media_id(item.url)
    if media_id is not None:
        return media_id
    if item.kind is MediaKind.IMAGE:
        return {"url": item.url}
    raise ModelCallInputError(
        f"attachment {item.url!r} (kind {item.kind.value}) is not held by the platform: a model call takes an uploaded "
        "file, or an image by its URL; a start_expr can leave it out"
    )


def _default_input(
    payload: dict[str, object], text: str, attachments: list[MediaItem] | None, unseen: ThreadUnseen
) -> dict[str, object]:
    """The turn's default input: its text (a structured event's as JSON text), its files and the lines it missed."""
    event = payload.get("event")
    return {
        "text": json.dumps(event) if event is not None else text or None,
        "attachments": [_attachment(item) for item in attachments or []],
        "unseen": unseen.lines_block(),
    }


def model_call_start(
    face: ModelCallFace,
    start: object,
    payload: dict[str, object],
    *,
    text: str,
    attachments: list[MediaItem] | None,
    unseen: ThreadUnseen,
) -> tuple[dict[str, object], bool]:
    """The model call's start input from the door contract's ``start``, and whether a start runs at all.

    No start program fills the exposed ``input`` with the default input; a start program's object is the start input
    as it built it, refused where it sets ``thread`` on a target that exposes it; null starts nothing.
    """
    if start is None:
        return {}, False
    if start is DOOR_START_DEFAULT:
        default: dict[str, object] = {}
        if face.input:
            default[MODEL_CALL_INPUT] = _default_input(payload, text, attachments, unseen)
        return default, True
    built = cast("dict[str, object]", start)
    if face.thread and MODEL_CALL_THREAD in built:
        raise ModelCallInputError(THREAD_OWNED_REFUSAL)
    return built, True


def owned_arguments(face: ModelCallFace, thread_id: str) -> dict[str, object]:
    """The arguments the route owns on the model call: the address's thread where the target exposes ``thread``."""
    return {MODEL_CALL_THREAD: thread_id} if face.thread else {}


async def record_turn_memory(route: ConversationRoute, thread_id: str) -> None:
    """Record on ``thread_id`` the checkpoint thread a start of ``route``'s model-call target is kept in now.

    Written before the dispatch, so no checkpoint thread is written without its record; a turn that then writes
    nothing leaves a record whose delete finds nothing.
    """
    from tai42_skeleton.operations.model_call.thread_store import target_thread

    thread = await target_thread(route.target_name, route_turn_principal(route), thread_id)
    await cache.get_conversations_manager().records.add_thread_memory(thread_id, thread.provider, thread.stored_name)


@asynccontextmanager
async def model_call_hand_over(record: ConversationRecord, unseen: ThreadUnseen) -> AsyncIterator[HandOverReceipt]:
    """Stamp ``record``'s lines handed for the span of the dispatch, the turn's hand-over receipt deposited.

    However the body ends, a receipt the call did not mark takes the stamp back, so the lines and the message are owed
    to the next turn.
    """
    await hand_turn(record.message_id, unseen, unseen.pending_ids)
    receipt = HandOverReceipt()
    token = set_hand_over_receipt(receipt)
    try:
        yield receipt
    finally:
        reset_hand_over_receipt(token)
        if not receipt.marked:
            await take_back_turn(record.message_id)


__all__ = [
    "MODEL_CALL_INPUT",
    "MODEL_CALL_THREAD",
    "THREAD_OWNED_REFUSAL",
    "ModelCallFace",
    "ModelCallInputError",
    "model_call_face",
    "model_call_hand_over",
    "model_call_start",
    "owned_arguments",
    "record_turn_memory",
]
