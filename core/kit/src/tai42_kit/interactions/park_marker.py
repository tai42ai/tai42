"""The wire-form park markers: each park signal's builder and strict reader where the object cannot travel.

A resuming driver recognizes a park by the RESULT shape (never a tool name): the in-process
client-tool seam stamps the suspended-interaction marker onto the tool result when an async ``ask``
returns its ``SuspendedInteraction`` sentinel, and a driver reads it back off the serialized tool
output. That marker carries the parked interaction id, its deadline, the park's resume OWNER and the
per-ask id lists — no driver or engine state. A ``ResumeBuffered`` (a resume that left sibling asks
open) travels as the resume-buffered marker carrying the still-open ids, and a ``ResumeHandedOff`` (a
resume that has no end to deliver) as the handed-off marker, which carries nothing. The reserved keys, their
JSON Schemas and the malformed-marker error are contract vocabulary
(:mod:`tai42_contract.interactions.park_markers`).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, cast

from tai42_contract.interactions import (
    RESUME_BUFFERED_MARKER_KEY,
    RESUME_HANDED_OFF_MARKER_KEY,
    SUSPENDED_INTERACTION_MARKER_KEY,
    MalformedParkMarkerError,
)

__all__ = [
    "carries_park_marker",
    "carries_resume_handed_off_marker",
    "read_resume_buffered_marker",
    "read_suspended_interaction_marker",
    "resume_buffered_marker",
    "resume_handed_off_marker",
    "suspended_interaction_marker",
]


def _marker_payload(content: Any, key: str) -> dict[str, Any] | None:
    """The payload the marker ``key`` carries in ``content``, the live dict or its JSON string, else ``None``."""
    value: Any = content
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError, RecursionError):
            # No marker nests deep enough to exhaust the parser's recursion.
            return None
    if not (isinstance(value, dict) and key in value):
        return None
    payload = cast("object", value[key])
    return cast("dict[str, Any]", payload) if isinstance(payload, dict) else None


def suspended_interaction_marker(
    interaction_id: str,
    expiry_at: datetime | None,
    resume_owner: str | None,
    *,
    interaction_ids: list[str],
    caller_interaction_ids: list[str],
) -> dict[str, Any]:
    """Build the reserved marker dict a platform-produced async park returns in place of an answer.

    ``expiry_at`` is rendered ISO-8601 (or ``None``) so the marker
    round-trips through JSON tool-output serialization unchanged.

    ``resume_owner`` is the park's :attr:`SuspendedInteraction.resume_owner`, carried on the
    WIRE FORM so a driver that claims the park off a serialized tool result — never having
    seen the sentinel object — can still check it owns it
    (:func:`~tai42_kit.interactions.park_adoption.assert_park_adoptable`). ``None`` names no
    owner, and no bound driver may adopt it: such a marker is treated as a nested/foreign park
    rather than silently claimed.

    ``interaction_ids`` are every ask this park represents and ``caller_interaction_ids`` the
    asks addressed to the caller (``to="caller"``), a nested run's among them, which
    ``interaction_ids`` may not name; both ride the wire so a driver reading the marker off a
    serialized tool result can MERGE them when it surfaces a whole step at one tool face.

    Disclosure: the ``resume_owner`` field rides the MCP wire wherever a park sentinel is
    serialized, so it exposes an internal resume-tool NAME to the caller. That caller already
    receives the interaction's ``continuation_tool`` on the stored question, so the name is not
    new information to it; the exposure is accepted.
    """
    return {
        SUSPENDED_INTERACTION_MARKER_KEY: {
            "interaction_id": interaction_id,
            "expiry_at": expiry_at.isoformat() if expiry_at is not None else None,
            "resume_owner": resume_owner,
            "interaction_ids": list(interaction_ids),
            "caller_interaction_ids": list(caller_interaction_ids),
        }
    }


def read_suspended_interaction_marker(content: Any) -> dict[str, Any] | None:
    """Read the reserved park marker back off a tool result, or ``None`` when the result is not a park.

    The tool-output serialization JSON-dumps a dict result to a string, so a
    resuming driver may see the marker as either the live dict or its JSON string;
    both are recognized. A ``str`` that is not JSON, or a JSON value without the
    reserved key, is a normal (non-park) result and yields ``None``. Returns the
    payload — ``interaction_id``, ``interaction_ids``, ``caller_interaction_ids``,
    ``expiry_at`` and ``resume_owner`` — when a well-formed marker is present.

    The payload is UNTRUSTED (tool-result content a model can also author), so it is
    SHAPE-CHECKED: one that is not a dict or carries no string ``interaction_id`` names nothing to
    resume and yields ``None``; one whose id lists are missing or not lists of strings, whose
    ``resume_owner`` is not a string or whose ``expiry_at`` is not an ISO-8601 time with its zone raises
    :class:`~tai42_contract.interactions.MalformedParkMarkerError`. A claimer passes ``resume_owner``
    to :func:`~tai42_kit.interactions.park_adoption.assert_park_adoptable`, which refuses a marker
    naming no owner.
    """
    payload = _marker_payload(content, SUSPENDED_INTERACTION_MARKER_KEY)
    if payload is None:
        return None
    interaction_id = payload.get("interaction_id")
    if not isinstance(interaction_id, str):
        return None
    for field in ("interaction_ids", "caller_interaction_ids"):
        ids = payload.get(field)
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in cast("list[object]", ids)):
            raise MalformedParkMarkerError(
                f"park marker for interaction {interaction_id!r} lacks a valid {field!r} list"
            )
    owner = payload.get("resume_owner")
    if owner is not None and not isinstance(owner, str):
        raise MalformedParkMarkerError(
            f"park marker for interaction {interaction_id!r} names a 'resume_owner' that is not a string"
        )
    expiry_at = payload.get("expiry_at")
    if expiry_at is not None and not _is_zoned_time(expiry_at):
        raise MalformedParkMarkerError(
            f"park marker for interaction {interaction_id!r} carries an 'expiry_at' that is not an ISO-8601 time "
            f"with its zone"
        )
    return payload


def _is_zoned_time(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def resume_buffered_marker(remaining_ids: list[str]) -> dict[str, Any]:
    """Build the reserved marker dict a ``ResumeBuffered`` travels as on a serialized wire.

    ``remaining_ids`` are the questions the waiting run still has open.
    """
    return {RESUME_BUFFERED_MARKER_KEY: {"remaining_ids": list(remaining_ids)}}


def read_resume_buffered_marker(content: Any) -> dict[str, Any] | None:
    """Read the reserved resume-buffered marker back off a tool result, or ``None`` when it is not one.

    Like :func:`read_suspended_interaction_marker`, the live dict and its JSON string are both
    recognized; a value without the reserved key, or whose payload is not a dict, yields ``None``.
    The payload is UNTRUSTED, so a payload without a list-of-strings ``remaining_ids`` raises
    :class:`~tai42_contract.interactions.MalformedParkMarkerError`. Returns the payload (``remaining_ids``).
    """
    payload = _marker_payload(content, RESUME_BUFFERED_MARKER_KEY)
    if payload is None:
        return None
    ids = payload.get("remaining_ids")
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in cast("list[object]", ids)):
        raise MalformedParkMarkerError("resume-buffered marker lacks a valid 'remaining_ids' list")
    return payload


def resume_handed_off_marker() -> dict[str, Any]:
    """Build the reserved marker dict a ``ResumeHandedOff`` travels as on a serialized wire."""
    return {RESUME_HANDED_OFF_MARKER_KEY: {}}


def carries_resume_handed_off_marker(content: Any) -> bool:
    """Whether a tool result, the live dict or its JSON string, is the reserved handed-off marker."""
    return _marker_payload(content, RESUME_HANDED_OFF_MARKER_KEY) is not None


def carries_park_marker(content: Any) -> bool:
    """Whether a tool result is one of the reserved park markers.

    Raises:
        MalformedParkMarkerError: It is one with a field that is not valid.
    """
    return (
        read_suspended_interaction_marker(content) is not None
        or read_resume_buffered_marker(content) is not None
        or carries_resume_handed_off_marker(content)
    )
