"""Shared tool-call request parsing for the tool doors.

Lives in its own ROUTE-FREE module (no ``@tai42_app.http.custom_route`` decorators)
so the synchronous ``/api/run-tool`` door and the background ``/api/tool-runs``
submit door can share the parser WITHOUT importing each other's route module —
importing a route module registers its routes as a side effect, so a shared
helper must not sit in one.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.retry import RetryLevel
from tai42_contract.states import StateSubject

from tai42_skeleton.operations.adapter import read_json_object, validate_body
from tai42_skeleton.operations.errors import BadRequestError


async def read_tool_call(request: Request) -> dict[str, Any]:
    """The operation's flat arguments of a tool-call body ``{tool_name, arguments, subject, retry}``.

    ``arguments`` defaults to ``{}``, ``subject`` to ``None`` and ``retry`` to its field's default when absent.
    ``subject`` is the :class:`~tai42_contract.states.StateSubject` the run indexes an async park under. Raises
    :class:`BadRequestError` on invalid JSON, a non-object body, a missing/empty ``tool_name``, a non-object
    ``arguments``, a ``subject`` that is no valid :class:`~tai42_contract.states.StateSubject`, or a ``retry``
    that names no :class:`~tai42_contract.retry.RetryLevel`.
    """
    body = await read_json_object(request)
    name = body.get("tool_name", "")
    if not isinstance(name, str) or not name:
        raise BadRequestError("body must contain a non-empty 'tool_name'")
    arguments = body.get("arguments", {})
    # ``arguments`` feeds the tool's validated kwargs; a non-object (array/scalar)
    # is a malformed request — reject it as a loud 400 here rather than letting it
    # fail deeper as a 500.
    if not isinstance(arguments, dict):
        raise BadRequestError("'arguments' must be a JSON object")
    return {
        "tool_name": name,
        "arguments": arguments,
        "subject": _read_subject(body.get("subject")),
        "retry": _read_retry(body),
    }


def _read_subject(raw: object) -> StateSubject | None:
    """Validate the body's optional ``subject`` into a :class:`StateSubject`.

    Absent or ``null`` yields ``None`` — a caller who names no subject leaves an async
    park un-indexed, exactly as when no subject can be named. Any present value is
    validated against the contract model; a malformed one (a non-object, an unknown
    ``target_kind``, a bad ``kind``/``key``) is a loud 400, never silently dropped.
    """
    if raw is None:
        return None
    return validate_body(StateSubject, raw, "'subject'")


def _read_retry(body: dict[str, object]) -> RetryLevel:
    """The body's ``retry`` choice; absent is the default, and a value naming no choice is a loud 400."""
    raw = body.get("retry", RetryLevel.NEVER_REACHED)
    try:
        return RetryLevel(raw)
    except ValueError as exc:
        choices = ", ".join(level.value for level in RetryLevel)
        raise BadRequestError(f"'retry' must be one of: {choices}") from exc
