"""Response models for the presets operations.

Cover ``/api/presets*``: the preset record rows and detail, the create / rename / delete results,
the version save / rollback / tag results and the draft validation verdict. Existing record
models (``DocumentVersion``) are imported and extended, never redefined here.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, RootModel
from tai42_contract.app.responses import FanoutSummary
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetInputMap, PresetOutputMap, PresetOwnership
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.versioning.models import DocumentVersion


class PresetRecordView(PresetOwnership):
    """A preset's record row: its ownership fields, its identity and its active body.

    ``extensions`` is the ordered extension combos; ``conflicted`` marks a quarantined record with its
    ``conflicted_reason`` (``null`` when clean) and ``displaced_from`` the name another tool or preset took
    from it (``null`` when none did), a conflict a rename ends; ``uses`` / ``used_by`` are the sorted other
    presets in the caller's reach that this body composes and that compose it. ``input_map`` / ``output_map``
    are the stored jq programs (inline text or a stored-body reference) and ``state_binding`` the stored
    states each run reads and writes, ``null`` when unset. ``conversions`` are the pairs of formats the caller's
    files are converted by, empty when none.
    """

    name: str
    base_tool: str
    description: str
    active_version: int
    extensions: list[list[str | dict[str, Any]]]
    output_schema: TemplatedText | dict[str, Any] | None
    input_schema: TemplatedText | dict[str, Any] | None
    input_map: PresetInputMap
    output_map: PresetOutputMap
    state_binding: StateBinding | None
    conversions: list[ConversionLine]
    conflicted: bool
    conflicted_reason: str | None
    displaced_from: str | None
    uses: list[str]
    used_by: list[str]


class PresetRecordList(RootModel[list[PresetRecordView]]):
    """One row per store-backed preset record, including conflicted rows."""


class PresetDetailView(PresetRecordView):
    """A single preset's record plus its active ``fixed_kwargs``."""

    fixed_kwargs: dict[str, Any]


class PresetCreateResult(PresetRecordView):
    """A created preset's record with the per-worker rebind fan-out report."""

    fanout: FanoutSummary


class PresetVersionSaveResult(DocumentVersion):
    """A newly saved preset version row with the per-worker rebind fan-out report (fields merged, not nested).

    ``notes`` is the lines the base tool's activation cascades returned about what they did.
    """

    fanout: FanoutSummary
    notes: list[str] = Field(default_factory=list)


class PresetRollbackResult(BaseModel):
    """The version a preset was rolled back to, with the rebind fan-out report.

    ``notes`` is the lines the base tool's activation cascades returned about what they did.
    """

    name: str
    active_version: int
    fanout: FanoutSummary
    notes: list[str] = Field(default_factory=list)


class PresetRenameResult(BaseModel):
    """A renamed preset.

    ``name`` is the new name and ``renamed_from`` the old one; the fan-out report is the new binding's
    propagation.
    """

    name: str
    renamed_from: str
    active_version: int
    fanout: FanoutSummary


class PresetDeleteResult(BaseModel):
    """A deleted preset with the per-worker removal fan-out report."""

    name: str
    deleted: bool
    fanout: FanoutSummary


class PresetValidateVerdict(BaseModel):
    """A preset draft validation verdict — ``valid`` is the absence of an ``error`` (both outcomes answer 200)."""

    valid: bool
    error: str | None


class PresetVersionTagsResult(BaseModel):
    """A preset version's replaced tag annotation."""

    name: str
    version: int
    tags: list[str]
