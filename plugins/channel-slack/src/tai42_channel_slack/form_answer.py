"""The entries a form view's payload carries, read from its ``view.state.values``.

Each entry is read back by the element type the modal drew for its field and lifted to the JSON type its
schema property declares; the answer door validates the result against the schema. A field's block id names
the field and the write count it was drawn under, so an entry made in a block since replaced is told apart.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from tai42_channel_slack.correlation import QuestionRecord, ViewRecord
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID, form_properties

__all__ = ["field_block_id", "split_block_id", "taken_entries"]


def field_block_id(name: str, count: int) -> str:
    """The block id a field is drawn under at its write count ``count``."""
    return f"{name}/{count}"


def split_block_id(block_id: str) -> tuple[str, int]:
    """The field and the write count a :func:`field_block_id` names; the field's name may itself hold a ``/``."""
    name, _, count = block_id.rpartition("/")
    return name, int(count)


def _raw_value(entry: Any, time_zone: str | None) -> str | None:
    """The submitted string of one scalar field, or ``None`` when it was left empty.

    A picked instant is written in ``time_zone``, UTC when it is ``None``.
    """
    if not isinstance(entry, dict):
        return None
    kind = entry.get("type")
    if kind in ("plain_text_input", "number_input", "email_text_input", "url_text_input"):
        value = entry.get("value")
        return value if isinstance(value, str) and value != "" else None
    if kind in ("datepicker", "timepicker"):
        # Slack keys the chosen value by element (``string | null``); an empty picker is
        # an unfilled field, like an empty text input. The ISO string returns unchanged.
        value = entry.get("selected_date" if kind == "datepicker" else "selected_time")
        return value if isinstance(value, str) and value != "" else None
    if kind == "datetimepicker":
        # Slack reports the instant as Unix seconds (``integer | null``).
        picked = entry.get("selected_date_time")
        if not isinstance(picked, int):
            return None
        return datetime.fromtimestamp(picked, UTC if time_zone is None else ZoneInfo(time_zone)).isoformat()
    if kind in ("static_select", "radio_buttons"):
        selected = entry.get("selected_option")
        if isinstance(selected, dict):
            value = selected.get("value")
            return value if isinstance(value, str) else None
        return None
    return None


def _array_value(entry: Any) -> list[str]:
    """The submitted list of one array field — an empty list when it was left unfilled.

    A ``multi_static_select``/``checkboxes`` field reads its ``selected_options`` values; a
    free multiple-choice ``plain_text_input`` splits its text one entry per non-blank line.
    """
    if not isinstance(entry, dict):
        return []
    kind = entry.get("type")
    if kind in ("multi_static_select", "checkboxes"):
        selected = entry.get("selected_options")
        if not isinstance(selected, list):
            return []
        return [opt["value"] for opt in selected if isinstance(opt, dict) and isinstance(opt.get("value"), str)]
    if kind == "plain_text_input":
        value = entry.get("value")
        if isinstance(value, str):
            return [line.strip() for line in value.splitlines() if line.strip()]
    return []


def _coerce(spec: dict[str, Any], raw: str) -> Any:
    """Lift a submitted string to the JSON type its schema property declares.

    Slack delivers every scalar input as a string. ``"true"``/``"false"`` for a
    ``boolean``, an integer literal for an ``integer`` and a finite literal for a
    ``number`` become the typed value; any other string is returned as submitted,
    and the answer door rejects a value of the wrong type against the schema with a
    field-located reason the modal shows inline. A non-finite ``number`` literal
    stays a string on purpose: as a float it would pass ``type: number`` and
    serialize to null.
    """
    ptype = spec.get("type")
    if ptype == "boolean":
        if raw == "true":
            return True
        if raw == "false":
            return False
        return raw
    if ptype == "integer":
        try:
            return int(raw)
        except ValueError:
            return raw
    if ptype == "number":
        try:
            parsed = float(raw)
        except ValueError:
            return raw
        # A non-finite float passes ``type: number`` and serializes to null; the
        # string does not pass, so it is forwarded for the door to reject.
        if not math.isfinite(parsed):
            return raw
        return parsed
    return raw


def _entered(spec: dict[str, Any], entry: Any, time_zone: str | None) -> Any:
    # One field's entry lifted to its schema type, ``None`` where the person left it empty.
    if spec.get("type") == "array":
        return _array_value(entry) or None
    raw = _raw_value(entry, time_zone)
    return None if raw is None else _coerce(spec, raw)


def taken_entries(question: QuestionRecord, view: ViewRecord, state_values: Mapping[str, Any]) -> dict[str, Any]:
    """The entries of a payload's ``view.state.values`` the view record takes, an emptied field's as ``None``.

    An entry whose block carries another write count than the record's was made in a block since replaced, and
    is left out. A string that does not denote its field's type is returned as submitted, for the answer door
    to refuse.
    """
    properties = form_properties(question.schema)
    taken: dict[str, Any] = {}
    for block_id, block in state_values.items():
        name, count = split_block_id(block_id)
        if count == view.counts[name]:
            taken[name] = _entered(properties[name], block.get(FIELD_ACTION_ID), view.time_zone)
    return taken
