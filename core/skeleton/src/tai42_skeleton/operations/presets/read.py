"""The preset read doors: list, get one, list/get a version, and the referees preview."""

from __future__ import annotations

import logging
from typing import Any, Literal

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.presets import PRESET_KIND, PresetOwnership
from tai42_contract.presets.errors import PresetVersionNotFoundError
from tai42_contract.versioning.models import DocumentVersion
from tai42_kit.db import component_store_configured

from tai42_skeleton.app import instance
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    OperationFailedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.holders import (
    delete_holders,
    holders_preview,
    removed_by_delete,
    rename_holders,
)
from tai42_skeleton.operations.live_config import live_judged_config
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.presets.conflicted import renamed_unbound
from tai42_skeleton.operations.presets.models import PresetRefereesQuery
from tai42_skeleton.operations.presets.reach import presets_read_in_reach, reached_bodies
from tai42_skeleton.operations.presets.views import _store_record_view
from tai42_skeleton.operations.reference_graph import _reference_maps
from tai42_skeleton.operations.response_models.holders import HoldersPreview
from tai42_skeleton.operations.response_models.presets import PresetDetailView, PresetRecordList
from tai42_skeleton.operations.response_models.shared import DocumentVersionList
from tai42_skeleton.presets.ownership import reached_preset
from tai42_skeleton.presets.secret_refs import mask_all_baked_secrets, redact_baked_secrets
from tai42_skeleton.tools.binding.errors import UnknownToolError

logger = logging.getLogger(__name__)


async def _redacted_fixed_kwargs(preset_name: str, base_tool: str, fixed_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Mask every baked value under a secret-typed leaf of ``base_tool``'s input schema.

    The one read-view redaction seam every preset read door funnels through, so no two
    doors drift: :func:`get_preset`, :func:`get_version` and :func:`list_versions` all
    call it. A baked ``SecretStr`` / ``format: password`` / ``writeOnly`` leaf is masked
    while an ``!ENV`` marker is kept (see :func:`redact_baked_secrets`); the stored body
    and the bind / execute paths keep the real value. When ``base_tool`` is not
    registered — an unbindable preset whose plugin is absent — no schema tells a secret
    leaf from a config one, so the read fails CLOSED and masks every baked leaf, logging
    a warning naming the preset and the unresolved base tool so the degraded read view is
    visible rather than a silent blanket mask (names only, never a baked value).
    """
    try:
        base = await instance.app.tools.get_tool(base_tool)
    except UnknownToolError:
        logger.warning(
            "preset %r read masks every baked value: its base tool %r is not registered, "
            "so secret-typed kwargs cannot be told from plain config",
            preset_name,
            base_tool,
        )
        return mask_all_baked_secrets(fixed_kwargs)
    return redact_baked_secrets(fixed_kwargs, base.parameters)


async def _redact_version_body(preset_name: str, body: dict[str, Any]) -> dict[str, Any]:
    """Return a version ``body`` with its baked ``fixed_kwargs`` masked through the read seam.

    A version body is an opaque store dict; only a preset-kind body carries both a
    ``base_tool`` and a ``fixed_kwargs`` mapping — redact it in place then, else pass the
    body through unchanged.
    """
    base_tool = body.get("base_tool")
    fixed_kwargs = body.get("fixed_kwargs")
    if isinstance(base_tool, str) and isinstance(fixed_kwargs, dict):
        body["fixed_kwargs"] = await _redacted_fixed_kwargs(preset_name, base_tool, fixed_kwargs)
    return body


@operation(summary="List presets", tags=["presets"], errors=[OperationFailedError], response_model=PresetRecordList)
async def list_presets() -> list[dict[str, Any]]:
    """One row per store-backed record in the caller's reach (the presets plus the ``conflicted`` quarantined ones).

    The population the presets management table shows: the caller's own presets, and the
    enabled ones shared with it while its role reads presets. A row's cross-references name
    presets of that population alone.
    """
    reached = await presets_read_in_reach()
    uses_map, used_by_map = await _reference_maps(reached_bodies(reached))
    return [
        _store_record_view(
            name,
            preset.active_version,
            preset.body,
            ownership=preset.ownership,
            uses=uses_map[name],
            used_by=used_by_map[name],
        )
        for name, preset in reached.items()
    ]


@operation(
    summary="Get a preset",
    tags=["presets"],
    errors=[NotFoundError, OperationFailedError, *USE_ERRORS],
    response_model=PresetDetailView,
)
async def get_preset(name: str) -> dict[str, Any]:
    """The store record + the active ``fixed_kwargs`` + the ``uses`` / ``used_by`` cross-references.

    A read of the preset: 404 for a name out of the caller's reach, 409 for a sharee's read
    of a disabled one. The cross-references name presets in the caller's reach alone, as the
    list's rows do.
    """
    await reached_preset(name, OwnershipAct.READ)
    reached = await presets_read_in_reach()
    # A name gone between the reach check and here was deleted concurrently — a genuine 404.
    preset = reached.get(name)
    if preset is None:
        raise NotFoundError(f"preset {name!r} not found")
    uses_map, used_by_map = await _reference_maps(reached_bodies(reached))
    view = _store_record_view(
        name,
        preset.active_version,
        preset.body,
        ownership=preset.ownership,
        uses=uses_map[name],
        used_by=used_by_map[name],
    )
    view["fixed_kwargs"] = await _redacted_fixed_kwargs(name, preset.body.base_tool, preset.body.fixed_kwargs)
    return view


@operation(
    summary="List a preset's versions",
    tags=["presets"],
    errors=[*USE_ERRORS],
    response_model=DocumentVersionList,
)
async def list_versions(name: str) -> list[dict[str, Any]]:
    """The full version history for a preset, a read of it; 404 for a name out of the caller's reach."""
    await reached_preset(name, OwnershipAct.READ)
    versions = await instance.app.presets.store.list_versions(name)
    dumped: list[dict[str, Any]] = []
    for version in versions:
        row = version.model_dump()
        row["body"] = await _redact_version_body(name, row["body"])
        dumped.append(row)
    return dumped


@operation(
    summary="Get a specific preset version",
    tags=["presets"],
    errors=[BadRequestError, NotFoundError, *USE_ERRORS],
    response_model=DocumentVersion,
)
async def get_version(name: str, version: str) -> dict[str, Any]:
    """One version of a preset by its integer version number.

    A non-integer segment is a 400 and an unknown version a 404.
    """
    try:
        version_num = int(version)
    except ValueError as exc:
        raise BadRequestError("version must be an integer") from exc
    await reached_preset(name, OwnershipAct.READ)
    try:
        row = await instance.app.presets.store.get_version(name, version_num)
    except PresetVersionNotFoundError as exc:
        raise NotFoundError(f"preset {name!r} has no version {version_num}") from exc
    result = row.model_dump()
    result["body"] = await _redact_version_body(name, result["body"])
    return result


async def require_preset(name: str, act: OwnershipAct) -> PresetOwnership:
    """Preset ``name``'s ownership record once the acting principal may do ``act`` on it.

    A conflicted record is a stored preset too. A store-less deploy holds no preset, so every
    name is out of reach there without a Postgres open.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        raise RecordOutOfReachError(PRESET_KIND, name)
    return await reached_preset(name, act)


@operation(
    summary="List live holders of this preset",
    tags=["presets"],
    errors=[ConflictError, OperationFailedError, ValidationRejectedError, *USE_ERRORS],
    request_model=PresetRefereesQuery,
    response_model=HoldersPreview,
)
async def preset_referees(name: str, action: Literal["rename", "delete"]) -> dict[str, Any]:
    """Every live holder a rename or delete of this preset would be refused on — the gate's own gather.

    ``action`` picks the gather: ``rename`` answers what the rename door blocks on — a 409 for
    a conflicted record, which the rename refuses first, but no holder for one whose name was
    taken, which it serves asking none — over the preset and every extension
    branch tool bound off it; ``delete`` what the delete door blocks on, over the tool names the
    delete removes. A read of the preset: 404 for a name out of the caller's reach; a referee
    raising propagates loudly, exactly as at the gate.
    """
    if action not in ("rename", "delete"):
        raise ValidationRejectedError(f"action is 'rename' or 'delete', got {action!r}")
    await require_preset(name, OwnershipAct.READ)
    if action == "rename":
        if renamed_unbound(name):
            holders = []
        else:
            config = await live_judged_config("preset_referees")
            holders = await rename_holders(name, instance.app.tools.branches_of(name), config)
    else:
        holders = await delete_holders(await removed_by_delete(name), await live_judged_config("preset_referees"))
    return await holders_preview(action, holders)
