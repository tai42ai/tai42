"""Record views, write-response shaping, and the dry-run verdict shape.

The row / response dicts every preset door returns, built once so no two doors drift.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.presets import PresetBody, PresetOwnership
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.operations._broadcast import fleet_fanout

if TYPE_CHECKING:
    from tai42_skeleton.operations.presets.create import CreateCrossReferences


def ownership_view(ownership: PresetOwnership) -> dict[str, Any]:
    """The ownership fields a preset row carries."""
    return ownership.model_dump(mode="json")


def _wire_body_field(value: Any) -> Any:
    """A body field as the record row carries it: a stored-body reference or a binding as its JSON object."""
    return value.model_dump(mode="json") if isinstance(value, TemplatedText | StateBinding) else value


def _store_record_view(
    name: str,
    active_version: int,
    body: PresetBody,
    *,
    ownership: PresetOwnership,
    uses: list[str],
    used_by: list[str],
) -> dict[str, Any]:
    """A store-backed record row: identity, ownership and active-body fields, conflict and cross-reference metadata.

    The ``conflicted`` flag (name in the quarantine map) with its ``conflicted_reason`` (the human-readable
    cause, ``null`` when not conflicted) and ``displaced_from`` (the name it lost to another tool or preset,
    which a rename frees it from, ``null`` when it lost none), plus the ``uses`` / ``used_by`` cross-references
    (sorted OTHER active presets in the caller's reach that this body composes, and that compose it — see
    :func:`_reference_maps`). Takes the already-fetched active ``body`` and this row's two reference lists so
    the row makes no read of its own.
    """
    mgr = instance.app.preset_manager
    return {
        "name": name,
        **ownership_view(ownership),
        "base_tool": body.base_tool,
        "description": body.description,
        "active_version": active_version,
        "extensions": [list(combo) for combo in body.extensions],
        "output_schema": _wire_body_field(body.output_schema),
        "input_schema": _wire_body_field(body.input_schema),
        "input_map": _wire_body_field(body.input_map),
        "output_map": _wire_body_field(body.output_map),
        "state_binding": _wire_body_field(body.state_binding),
        "conversions": [line.model_dump(mode="json") for line in body.conversions],
        "conflicted": mgr.is_quarantined(name),
        "conflicted_reason": mgr.quarantine_reason(name),
        "displaced_from": mgr.displaced_from(name),
        "uses": uses,
        "used_by": used_by,
    }


def _create_response(
    name: str,
    body: PresetBody,
    *,
    active_version: int,
    ownership: PresetOwnership,
    report: FleetResult,
    cross: CreateCrossReferences,
) -> dict[str, Any]:
    """The create response every create door returns, built once so no two doors drift.

    The record row of the ``body`` just stored plus its ``uses`` / ``used_by``, with the per-worker rebind fan-out
    report embedded under ``fanout``. The cross-references are the presets in the creator's
    reach read just before the commit plus the new body, so a create that commits answers its record view;
    a write to another preset landing between that read and the response is not in it (the
    list and get rows read fresh). The ``fanout`` (the same shape the template writers
    return) is the read-your-writes barrier signal — proof the new binding propagated to
    every serving worker, not only the one that applied this call.
    """
    view = _store_record_view(name, active_version, body, ownership=ownership, uses=cross.uses, used_by=cross.used_by)
    view["fanout"] = fleet_fanout(report)
    return view


def _save_version_response(row: Any, report: FleetResult, notes: list[str]) -> dict[str, Any]:
    """The save-version response every save door returns, built once so no two doors drift.

    The new version row plus the per-worker rebind fan-out report embedded under ``fanout`` (mirrors the
    template writers) — the read-your-writes barrier proving the new version reached every serving worker.
    ``notes`` is the activation cascades' lines.
    """
    return {**row.model_dump(), "fanout": fleet_fanout(report), "notes": notes}


def _verdict(error: str | None) -> dict[str, Any]:
    """A validation verdict — ``valid`` is the absence of an ``error``.

    The op returns 200 for BOTH outcomes: an invalid draft is a SUCCESSFUL validation, not a request failure.
    """
    return {"valid": error is None, "error": error}
