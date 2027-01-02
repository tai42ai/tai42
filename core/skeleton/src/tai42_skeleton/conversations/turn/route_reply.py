"""The route's reply: a run's result, or its caller asks, mapped through the route's reply program to an outcome.

Every target kind's reply runs it: a tool turn's result, a parked run's late completion and a session's reply.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from tai42_contract.app import tai42_app
from tai42_contract.conversations import AnswerPart, ConversationRoute, door_channel
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import run_jq_bounded
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn.context import _turn_block
from tai42_skeleton.conversations.turn.outcome import (
    _FailedOutcome,
    _ResolvedOutcome,
    _SilentOutcome,
    _text_part,
    _tool_error,
)
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.conversations.turn.tool_result import _result_shape
from tai42_skeleton.interactions.moving_dates import part_with_times_written

if TYPE_CHECKING:
    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

logger = logging.getLogger("tai42_skeleton.conversations.turn")


class _ReplyArrayError(ValueError):
    """A reply array with no message to send or with an element that is none; ``fault`` names which, value-free."""

    def __init__(self, message: str, *, fault: str) -> None:
        super().__init__(message)
        self.fault = fault


async def mapped_reply(
    route: ConversationRoute,
    result: object,
    *,
    turn: dict[str, object] | None,
    asks: list[dict[str, Any]],
    parked: list[dict[str, Any]],
) -> _SilentOutcome | _ResolvedOutcome | _FailedOutcome:
    """The outcome a run's ``result`` (or its caller ``asks``) maps to through the route's reply.

    The reply (:func:`_tool_reply`) is an answer, or a silent outcome when it is null or blank. A
    reply the route cannot map is the turn's error outcome (:func:`_reply_failure`), logged by
    :func:`log_unmapped_result`.
    """
    try:
        parts = _reply_parts(await _tool_reply(route, result, turn=turn, asks=asks, parked=parked))
    except Exception as exc:
        log_unmapped_result(route, result, exc)
        return _tool_error(_reply_failure(route, exc), failure_kind="reply_failed")
    if parts is None:
        return _SilentOutcome()
    return _ResolvedOutcome(parts=parts)


def log_unmapped_result(route: ConversationRoute, result: object, exc: Exception) -> None:
    """Log that ``result`` could not be made a reply through ``route``: ``exc``'s class and the result's shape.

    The text of ``exc`` and of its causes can quote the result, so neither it nor a traceback is logged: the
    failed outcome's record carries it.
    """
    logger.error(
        "conversations: mapping the run's result to a reply for route %r failed with %s; the result had shape: %s",
        route.route_name,
        type(exc).__name__,
        _result_shape(result),
    )


def _reply_failure(route: ConversationRoute, exc: Exception) -> str:
    """The failure text of a result or caller-asks outcome the route's reply mapping refused."""
    return error_text(exc) if route.reply_expr is None else f"reply_expr error: {error_text(exc)}"


def _not_a_reply(fault: str) -> ValueError:
    """The refusal of a result that is itself no reply, on a route with no reply_expr to build one from it."""
    return ValueError(f"the tool's result is not a reply: {fault}; set a reply_expr on the route that builds the reply")


async def _tool_reply(
    route: ConversationRoute,
    result: object,
    *,
    turn: dict[str, object] | None,
    asks: list[dict[str, Any]],
    parked: list[dict[str, Any]],
) -> str | list[AnswerPart] | None:
    """The reply a started run's outcome maps to.

    Either ``None`` for a silent outcome, a single string, or an ORDERED LIST OF
    RICH :class:`AnswerPart` messages the delivery machine sends as separate
    messages in order. No ``reply_expr`` → the result must itself be ``None``, a
    string, or a list (so a caller-asks outcome, whose ``result`` is null, is silent).
    Otherwise the jq program over the run's result as ``.`` (null for a caller-asks outcome),
    with ``$turn`` (this turn's ids/subject, null on a late delivery whose record aged out),
    ``$asks`` (the caller ask entries, empty on a plain result) and ``$parked`` (the run's parked
    interactions) bound beside it, composed in the route owner's view of the jq library; it MUST emit
    exactly one value and it MUST be null, a string, or an array.

    A reply ARRAY is the multi-message authoring surface: each element is EITHER a plain
    string (shorthand for a text-only part) or a part OBJECT (``{message, media?, options?,
    template?}``) — both normalize to the one internal :class:`AnswerPart` model. An empty
    array, a blank string element, or a malformed part object (an unknown key, a bad shape) is
    a loud ``ValueError`` — never silently coerced (order is meaning; parts are strict from
    birth).
    """
    if route.reply_expr is None:
        if result is None or isinstance(result, str):
            return result
        if isinstance(result, list):
            try:
                return _checked_reply_parts(result)
            except _ReplyArrayError as exc:
                raise _not_a_reply(exc.fault) from exc
        raise _not_a_reply(f"it is of type {type(result).__name__}, not null, a string or a list of message parts")
    # Render the templated reply_expr to its jq program IMMEDIATELY before evaluating it; a
    # by-id text whose stored resource cannot be fetched raises here and is surfaced as the
    # route's loud reply_expr error.
    program = await tai42_app.storage.resource_manager.render_templated_text(route.reply_expr)
    # Bounded at one, so an over-emitting program is capped rather than materialized whole. The
    # result is the ``.`` (null when the run asked its caller); ``$turn`` / ``$asks`` / ``$parked``
    # ride beside it (``$turn`` null on a late delivery whose originating record has aged out).
    async with bound_view(route.owner):
        values = await run_jq_bounded(program, result, 1, variables={"turn": turn, "asks": asks, "parked": parked})
    if len(values) != 1:
        raise ValueError(f"reply_expr must emit exactly one value, emitted {'more than one' if values else 'none'}")
    reply = values[0]
    if reply is None or isinstance(reply, str):
        return reply
    if isinstance(reply, list):
        return _checked_reply_parts(reply)
    raise ValueError(f"reply_expr must emit null, a string, or an array of parts, emitted {type(reply).__name__}")


def _checked_reply_parts(value: list[object]) -> list[AnswerPart]:
    """A tool reply array normalized to ordered :class:`AnswerPart` messages.

    Non-empty, and every element EITHER a plain string (a text-only part) or a
    part object. A blank string, a malformed/unknown-key part object
    (``AnswerPart`` is ``extra="forbid"``), or an unsupported element type is a
    loud ``ValueError`` — an empty array has no message to send, and a bad element
    would deliver an empty or garbled part.
    """
    if not value:
        raise _ReplyArrayError(
            "a tool reply array must carry at least one message, emitted an empty array", fault="the list is empty"
        )
    parts: list[AnswerPart] = []
    for index, element in enumerate(value):
        if isinstance(element, str):
            if not element.strip():
                raise _ReplyArrayError(
                    f"tool reply array element {index} is a blank string; a text part must be non-blank",
                    fault=f"element {index} is a blank string",
                )
            parts.append(_text_part(element))
        elif isinstance(element, dict):
            try:
                parts.append(AnswerPart.model_validate(part_with_times_written(element)))
            except ValueError as exc:
                raise _ReplyArrayError(
                    f"tool reply array element {index} is not a valid part: {exc}",
                    fault=f"element {index} is not a message part",
                ) from exc
        else:
            raise _ReplyArrayError(
                f"tool reply array element {index} must be a string or a part object, got {type(element).__name__}",
                fault=f"element {index} is not a message part",
            )
    return parts


def _reply_parts(reply: str | list[AnswerPart] | None) -> list[AnswerPart] | None:
    """The ordered parts a :func:`_tool_reply` result delivers, or ``None`` for a silent outcome.

    A ``None`` reply and a blank single string are both silent; a non-blank
    single string is one text part; a list is already normalized and validated by
    :func:`_tool_reply`, so it passes through as the ordered parts.
    """
    if reply is None:
        return None
    if isinstance(reply, str):
        return [_text_part(reply)] if reply.strip() else None
    return reply


async def rebuild_late_reply_turn(
    answered: ConversationRecord,
    route: ConversationRoute,
    *,
    thread_id: str,
    unseen: ThreadUnseen,
    delivery_route: ConversationRoute,
    client_address: str,
    locales: tuple[str, ...],
) -> dict[str, object]:
    """Rebuild the ``$turn`` block a late reply maps against, from the record of the message its turn answered.

    The generic ``turn`` block a live tool turn surfaces, its files without what they were converted to: a late reply
    hands no file on, so it converts none. ``route`` is the route the reply maps through; ``delivery_route`` and
    ``client_address`` are the target the reply is sent to. The block's ``reply_window`` is read FRESH for that target,
    so a long run sees the window as it stands when it replies; ``locales`` are the conversation's languages.
    ``thread_id`` is the thread the reply is delivered on and ``unseen`` is that thread as the reply's target reads it
    as of the reply. A failed read raises to the caller.
    """
    window = await read_turn_reply_window(
        door_channel(delivery_route.door), delivery_route.our_identity, client_address
    )
    return _turn_block(
        answered,
        route,
        address=client_address,
        person=None,
        locales=locales,
        thread_id=thread_id,
        reply_window=window,
        unseen=unseen,
    )


__all__ = ["log_unmapped_result", "mapped_reply", "rebuild_late_reply_turn"]
