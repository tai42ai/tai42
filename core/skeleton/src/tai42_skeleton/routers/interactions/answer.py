"""Human answer and cancel door adapters for the interactions surface."""

from __future__ import annotations

import sys

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from tai42_kit.net.request_body import RequestBodyTooLargeError, read_bounded_body

from tai42_skeleton.operations import (
    BadRequestError,
    PayloadTooLargeError,
    operation_metadata_of,
    register_operation_route,
)
from tai42_skeleton.operations.adapter import parse_json_object
from tai42_skeleton.operations.interactions import PersonReply
from tai42_skeleton.operations.interactions import answer_interaction as _answer_interaction_op
from tai42_skeleton.operations.interactions import cancel_interaction as _cancel_interaction_op
from tai42_skeleton.operations.interactions import react_interaction as _react_interaction_op
from tai42_skeleton.routers.interactions.family_door import API_INTERACTIONS_DOOR

register_door(API_INTERACTIONS_DOOR)

# This submodule's OWN package object (the one it was imported as part of), captured at
# import time from ``sys.modules`` — NOT ``from tai42_skeleton.routers import interactions``,
# whose parent-attribute read is stale mid-reload. The seam symbols
# (``client_ctx``/``interactions_settings``/…) are read through it at call time, so a test's
# patch on this package alias is the single point the door reads.
_pkg = sys.modules["tai42_skeleton.routers.interactions"]


async def _extract_answer(request: Request) -> dict:
    """Read + bound the human-answer body at the HTTP edge into the operation's flat ``answer`` argument.

    The body carries exactly one of ``answer`` (a value) and ``answer_text`` (a person's typed
    reply, handed on as a :class:`PersonReply`). The byte cap (413), invalid JSON (400), neither or
    both keys (400) and an ``answer_text`` that is no string (400) are the door's loud rejections —
    made here so the operation receives an already-parsed answer (the adapter's plain parse would
    yield 422).
    """
    settings = _pkg.interactions_settings()
    try:
        raw = await read_bounded_body(request, settings.callback_max_body_bytes)
    except RequestBodyTooLargeError as exc:
        raise PayloadTooLargeError("payload too large") from exc
    body = parse_json_object(raw)
    if "answer" in body and "answer_text" in body:
        raise BadRequestError("body must contain one of 'answer' and 'answer_text', not both")
    if "answer" in body:
        return {"answer": body["answer"]}
    if "answer_text" not in body:
        raise BadRequestError("body must contain 'answer' or 'answer_text'")
    answer_text = body["answer_text"]
    if not isinstance(answer_text, str):
        raise BadRequestError("answer_text must be a string")
    return {"answer": PersonReply(answer_text)}


answer = register_operation_route(
    tai42_app,
    operation_metadata_of(_answer_interaction_op),
    door=API_INTERACTIONS_DOOR.name,
    path="/api/interactions/{interaction_id}/answer",
    method="POST",
    context_extractor=_extract_answer,
    action="write",
)


async def _extract_react(request: Request) -> dict:
    """Read + bound the mid-form reaction body into the operation's ``event``/``values`` arguments.

    The SAME byte cap (413), invalid JSON (400), and missing-key (400) rejections the answer
    door applies — the in-app reaction door inherits the answer door's caps, adding nothing.
    """
    settings = _pkg.interactions_settings()
    try:
        raw = await read_bounded_body(request, settings.callback_max_body_bytes)
    except RequestBodyTooLargeError as exc:
        raise PayloadTooLargeError("payload too large") from exc
    body = parse_json_object(raw)
    if "event" not in body or "values" not in body:
        raise BadRequestError("body must contain 'event' and 'values'")
    return {"event": body["event"], "values": body["values"]}


react = register_operation_route(
    tai42_app,
    operation_metadata_of(_react_interaction_op),
    door=API_INTERACTIONS_DOOR.name,
    path="/api/interactions/{interaction_id}/react",
    method="POST",
    context_extractor=_extract_react,
    action="write",
)


# POST (never DELETE) mirrors the sibling ``/answer`` door: cancel is a named
# state-transition SUB-ACTION on the interaction, not a full-resource delete. The
# router uses no DELETE verb, and DELETE would wrongly connote removing the
# interaction's conversation thread — the one thing this feature explicitly does NOT
# do. The door takes no body (the interaction id is the whole request), so it needs
# no ``context_extractor``: the adapter binds ``interaction_id`` from the path alone.
cancel = register_operation_route(
    tai42_app,
    operation_metadata_of(_cancel_interaction_op),
    door=API_INTERACTIONS_DOOR.name,
    path="/api/interactions/{interaction_id}/cancel",
    method="POST",
    action="write",
)
