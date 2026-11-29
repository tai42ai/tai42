"""The presets contract: the ``PresetSpec`` model, ``PresetBody`` shape, errors, and store.

Covers the :class:`~tai42_contract.agent.base.PresetSpec` data model, the
:class:`PresetBody` persisted shape, the preset-specific errors, and the
:class:`PresetStore` Protocol.

A *preset* is a base tool with a partial set of keyword arguments baked in,
exposed as a new named, versioned tool. It is the FIRST typed VIEW over the
generic versioned-document store (``kind="preset"``): the store holds the opaque
body, this Protocol is the typed interface over it. tai42-contract owns only the
Protocol + models + errors; the concrete view that delegates to the store,
validates/reshapes the body, and maps the generic errors to these preset errors
lives in the skeleton (no versioning code in the view).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol, runtime_checkable

from tai42_contract.agent.base import PresetSpec
from tai42_contract.manifest import ExtensionElement
from tai42_contract.preset_stages import PresetOutputStage, PresetParkStages, preset_output_failed_outcome
from tai42_contract.presets.errors import (
    PresetError,
    PresetExistsError,
    PresetNameConflictError,
    PresetNotFoundError,
    PresetVersionNotFoundError,
)
from tai42_contract.presets.models import (
    CARRY_FORWARD,
    PRESET_INPUT_MAP_ANNOTATION,
    PRESET_OUTPUT_MAP_ANNOTATION,
    CarryForward,
    PresetBody,
    PresetInputMap,
    PresetInputSchemaSupport,
    PresetOutputMap,
    PresetSeed,
    PresetSeedToolMeta,
)
from tai42_contract.presets.ownership import PRESET_KIND, PresetOwnership
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.versioning.models import DocumentRecord, DocumentVersion

#: A per-base-tool write validator: given the FULL body about to persist, returns
#: the BLOCKING issue lines that forbid the write (empty = pass). Blocking only —
#: warnings are not a write-path concept.
PresetWriteValidator = Callable[[PresetBody], Awaitable[Sequence[str]]]


@runtime_checkable
class PresetStore(Protocol):
    """The typed interface over the versioned-document store with ``kind="preset"``.

    Delegation, body validation/reshaping, and error mapping are the concrete
    (skeleton) view's job — this Protocol pins only the surface. A preset body is
    always the full :class:`PresetBody` (``{base_tool, description, fixed_kwargs,
    extensions}``); the editable-field methods reconstruct it under the
    carry-forward rules documented on :meth:`save_version`.
    """

    async def create_preset(
        self,
        spec: PresetSpec,
        extensions: Sequence[Sequence[ExtensionElement]],
        output_schema: TemplatedText | dict[str, Any] | None = None,
        input_schema: TemplatedText | dict[str, Any] | None = None,
        *,
        input_map: TemplatedText | str | None = None,
        output_map: TemplatedText | str | None = None,
        state_binding: StateBinding | None = None,
        tags: list[str] | None = None,
        ownership: PresetOwnership,
    ) -> DocumentRecord:
        """Create a versioned preset owned as ``ownership`` says.

        ``spec`` carries ``name``/``description``/
        ``base_tool``/``fixed_kwargs``; ``extensions`` (the combos list) and the
        optional ``output_schema`` / ``input_schema`` / ``input_map`` / ``output_map`` ride alongside — all of them
        land in the persisted :class:`PresetBody`. ``tags`` labels version 1 in the
        SAME create commit (``None`` leaves it untagged); a caller that must tag the
        first version does so atomically, never through a separate follow-up write.
        Raise :class:`ValueError` on a blank ``description``,
        :class:`PresetExistsError` on a duplicate name,
        :class:`PresetNameConflictError` if the name collides with a base tool.
        """
        ...

    async def save_version(
        self,
        name: str,
        fixed_kwargs: dict[str, Any] | None = None,
        extensions: Sequence[Sequence[ExtensionElement]] | None = None,
        output_schema: TemplatedText | dict[str, Any] | CarryForward | None = CARRY_FORWARD,
        description: str | None = None,
        *,
        input_schema: TemplatedText | dict[str, Any] | CarryForward | None = CARRY_FORWARD,
        input_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD,
        output_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD,
        state_binding: StateBinding | CarryForward | None = CARRY_FORWARD,
        tags: list[str] | None = None,
    ) -> DocumentVersion:
        """Append a new version from the editable body fields.

        ``tags`` labels the new version in the SAME save commit (``None`` leaves it
        untagged, the door's default); a caller that must tag the version does so
        atomically, never through a separate follow-up write.

        A version body is the FULL :class:`PresetBody`, so the view reconstructs
        the new body by ALWAYS carrying ``base_tool`` forward from the ACTIVE
        version body, then applying each of ``fixed_kwargs``, ``extensions`` under
        one UNIFORM sentinel: omitted/``None`` = carry the active value forward
        unchanged; an explicit empty list (``extensions=[]``) = deliberately CLEAR
        that field. An explicitly provided empty list is a value, never "not
        provided". ``output_schema``, ``input_schema``, ``input_map`` and
        ``output_map`` each follow the SAME rule but with a distinct
        :data:`CARRY_FORWARD` sentinel (their cleared state is ``None``, so ``None``
        cannot double as "not provided"): omitted = carry forward, an explicit
        ``None`` = clear, an explicit value = wins.
        ``description`` is editable per
        version: ``None`` = carry the active description forward, an explicit
        non-empty string = set it. The RESULTING description — explicit or carried
        — is validated non-empty (raising :class:`ValueError`, surfaced as a 400),
        so an explicit ``""`` is rejected. An empty INNER combo
        (``[[]]`` or any ``[]`` member of ``extensions``) is REJECTED. The new body
        never DROPS a field. Raise :class:`PresetNotFoundError` if the preset is
        absent.
        """
        ...

    async def list_presets(self) -> list[DocumentRecord]:
        """List the active versioned presets."""
        ...

    async def get_preset(self, name: str) -> DocumentRecord:
        """Fetch a preset's active record.

        Raise :class:`PresetNotFoundError` if absent.
        """
        ...

    async def preset_ownership(self, name: str) -> PresetOwnership:
        """The ownership record of preset ``name``.

        Raise :class:`PresetNotFoundError` if absent, and ``ValueError`` for a stored preset that
        carries no valid ownership record.
        """
        ...

    async def list_preset_ownership(self) -> list[tuple[str, PresetOwnership]]:
        """Every active preset's name and ownership record, in name order."""
        ...

    async def set_preset_ownership(self, name: str, ownership: PresetOwnership) -> None:
        """Replace preset ``name``'s ownership record, its versions untouched.

        Raise :class:`PresetNotFoundError` if absent.
        """
        ...

    async def get_active_kwargs(self, name: str) -> dict[str, Any]:
        """Return the active version's baked ``fixed_kwargs``.

        Raise :class:`PresetNotFoundError` if absent.
        """
        ...

    async def list_versions(self, name: str) -> list[DocumentVersion]:
        """List every version of the preset, each carrying its ``is_current`` signal.

        Raise :class:`PresetNotFoundError` if the preset is absent.
        """
        ...

    async def get_version(self, name: str, version: int) -> DocumentVersion:
        """Fetch one version.

        Raise :class:`PresetVersionNotFoundError` if that version does not exist.
        """
        ...

    async def get_active_body(self, name: str) -> PresetBody:
        """Return the FULL active-version body (``{base_tool, description, fixed_kwargs, extensions}``).

        So reload/startup can re-register from the whole body, not just
        ``fixed_kwargs``. Raise :class:`PresetNotFoundError` if absent.
        """
        ...

    async def rollback(self, name: str, version: int) -> DocumentRecord:
        """Re-point the active version to ``version`` (no data copy).

        Raise :class:`PresetVersionNotFoundError` if that version does not exist.
        """
        ...

    async def soft_delete(self, name: str) -> None:
        """Soft-delete the preset, keeping its version history (audit).

        Raise :class:`PresetNotFoundError` if absent.
        """
        ...

    async def rename_preset(self, name: str, new_name: str) -> DocumentRecord:
        """Re-key a preset from ``name`` to ``new_name``.

        Delegates to the generic store's rename under
        ``kind="preset"``. The version history, every per-version
        ``tags`` label, and the ``active_version`` pointer are preserved by the store
        contract — a rename moves a key, it never rewrites the body. Raise
        :class:`PresetNotFoundError` for an absent ``name``, :class:`PresetExistsError`
        when ``new_name`` is already a live preset, and :class:`PresetNameConflictError`
        when the injected collision predicate says ``new_name`` is held by a live
        non-preset tool (the same predicate :meth:`create_preset` consults).
        """
        ...


__all__ = [
    "CARRY_FORWARD",
    "PRESET_INPUT_MAP_ANNOTATION",
    "PRESET_KIND",
    "PRESET_OUTPUT_MAP_ANNOTATION",
    "CarryForward",
    "PresetBody",
    "PresetError",
    "PresetExistsError",
    "PresetInputMap",
    "PresetInputSchemaSupport",
    "PresetNameConflictError",
    "PresetNotFoundError",
    "PresetOutputMap",
    "PresetOutputStage",
    "PresetOwnership",
    "PresetParkStages",
    "PresetSeed",
    "PresetSeedToolMeta",
    "PresetSpec",
    "PresetStore",
    "PresetVersionNotFoundError",
    "PresetWriteValidator",
    "preset_output_failed_outcome",
]
