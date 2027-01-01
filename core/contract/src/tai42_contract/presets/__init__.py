"""The presets contract: the ``PresetSpec`` model, ``PresetBody`` shape, errors, and store.

Covers the :class:`~tai42_contract.presets.spec.PresetSpec` data model and its
:data:`~tai42_contract.presets.spec.PRESET_NAME_PATTERN` name law, the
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

from tai42_contract.manifest import ExtensionElement
from tai42_contract.media_formats import ConversionLine
from tai42_contract.preset_stages import PresetOutputStage, PresetParkStages, preset_output_failed_outcome
from tai42_contract.presets.errors import (
    PresetActiveVersionMovedError,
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
from tai42_contract.presets.spec import PRESET_NAME_PATTERN, PresetSpec
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.versioning import VersionedStoreTransaction
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord, DocumentVersion

#: A per-base-tool write validator: given the preset's name and the FULL body about to
#: persist under it, returns the BLOCKING issue lines that forbid the write (empty = pass).
#: Blocking only — warnings are not a write-path concept. While it runs, a read of the name
#: still answers with the version active before the write, or none on a create.
PresetWriteValidator = Callable[[str, PresetBody], Awaitable[Sequence[str]]]

#: A per-base-tool activation cascade: given the name of a preset whose active version changed — a new
#: version saved, or a stored version made active again, by any door — brings what its owner keeps beside
#: that preset to the body now active, read through the presets store, and returns the lines a person
#: reads about what it did, in its own words, one per thing done, none where it did nothing. The platform
#: calls it once per activation, on the worker that made it, after the version is in the store and, for
#: a save or a rollback, bound on that worker and fanned out to every worker (a restored version binds
#: at the next load of the presets); for the preset alone (an extension branch tool has no version);
#: never for a creation (no version before) nor for an activation the platform undid itself. The
#: cascade reads the active body itself, so two doors racing on one preset each act on what is active
#: when they read, and calling it again for a body it saw changes nothing and returns no line: it is
#: idempotent. The platform never reads a line; every door that changes an active version carries the
#: lines in its answer, in the order the cascades ran. A cascade raising fails the door loudly with the
#: version standing active; the platform undoes nothing, calls no later cascade of the base tool, and
#: carries no line of that activation. The platform does not order the cascades of a base tool.
PresetActivationCascade = Callable[[str], Awaitable[Sequence[str]]]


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
        conversions: Sequence[ConversionLine] | None = None,
        tags: list[str] | None = None,
        ownership: PresetOwnership,
        tx: VersionedStoreTransaction | None = None,
    ) -> DocumentRecord:
        """Create a versioned preset owned as ``ownership`` says.

        ``spec`` carries ``name``/``description``/
        ``base_tool``/``fixed_kwargs``; ``extensions`` (the combos list) and the
        optional ``output_schema`` / ``input_schema`` / ``input_map`` / ``output_map`` ride alongside, as do
        the ``conversions`` of the caller's files (``None`` stores none) — all of them
        land in the persisted :class:`PresetBody`. ``tags`` labels version 1 in the
        SAME create commit (``None`` leaves it untagged); a caller that must tag the
        first version does so atomically, never through a separate follow-up write.
        Raise :class:`PresetExistsError` on a duplicate name,
        :class:`PresetNameConflictError` if the name collides with a base tool. Runs within the
        versioned store's ``tx`` when one is supplied.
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
        conversions: Sequence[ConversionLine] | None = None,
        tags: list[str] | None = None,
        checked: ActiveVersion[PresetBody] | None = None,
        tx: VersionedStoreTransaction | None = None,
    ) -> DocumentVersion:
        """Append a new version from the editable body fields.

        ``tags`` labels the new version in the SAME save commit (``None`` leaves it
        untagged, the door's default); a caller that must tag the version does so
        atomically, never through a separate follow-up write.

        A version body is the FULL :class:`PresetBody`, so the view reconstructs
        the new body by ALWAYS carrying ``base_tool`` forward from the ACTIVE
        version body, then applying each of ``fixed_kwargs``, ``extensions``, ``conversions`` under
        one UNIFORM sentinel: omitted/``None`` = carry the active value forward
        unchanged; an explicit empty list (``extensions=[]``, ``conversions=[]``) = deliberately CLEAR
        that field. An explicitly provided empty list is a value, never "not
        provided". ``output_schema``, ``input_schema``, ``input_map`` and
        ``output_map`` each follow the SAME rule but with a distinct
        :data:`CARRY_FORWARD` sentinel (their cleared state is ``None``, so ``None``
        cannot double as "not provided"): omitted = carry forward, an explicit
        ``None`` = clear, an explicit value = wins.
        ``description`` is editable per
        version: ``None`` = carry the active description forward, an explicit
        string = set it. The new body never DROPS a field.

        ``checked`` is the active version the caller judged its new body over: the left-out
        fields are filled from it, never from a version made active since. Omitted, they are
        filled from the version active as the save begins. Either way the save is held to the
        version it was filled from: raise :class:`PresetActiveVersionMovedError`, writing
        nothing, where that version is no longer the active one. Raise
        :class:`PresetNotFoundError` if the preset is absent. Runs within the versioned store's
        ``tx`` when one is supplied.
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

    async def rollback(
        self,
        name: str,
        version: int,
        *,
        checked: ActiveVersion[PresetBody] | None = None,
        tx: VersionedStoreTransaction | None = None,
    ) -> DocumentRecord:
        """Re-point the active version to ``version`` (no data copy).

        ``checked`` is the active version the caller read: raise
        :class:`PresetActiveVersionMovedError`, writing nothing, where it is no longer the active
        one. Raise :class:`PresetVersionNotFoundError` if ``version`` does not exist. Runs within
        the versioned store's ``tx`` when one is supplied.
        """
        ...

    async def soft_delete(self, name: str, *, tx: VersionedStoreTransaction | None = None) -> None:
        """Soft-delete the preset, keeping its version history (audit).

        Raise :class:`PresetNotFoundError` if absent. Runs within the versioned store's ``tx``
        when one is supplied.
        """
        ...

    async def rename_preset(
        self,
        name: str,
        new_name: str,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[PresetBody] | None = None,
    ) -> DocumentRecord:
        """Re-key a preset from ``name`` to ``new_name``.

        Delegates to the generic store's rename under
        ``kind="preset"``. The version history, every per-version
        ``tags`` label, and the ``active_version`` pointer are preserved by the store
        contract — a rename moves a key, it never rewrites the body. ``checked`` is the active
        version the caller read: raise :class:`PresetActiveVersionMovedError`, writing nothing,
        where it is no longer the active one. Raise
        :class:`PresetNotFoundError` for an absent ``name``, :class:`PresetExistsError`
        when ``new_name`` is already a live preset, and :class:`PresetNameConflictError`
        when the injected collision predicate says ``new_name`` is held by a live
        non-preset tool (the same predicate :meth:`create_preset` consults). Runs within the
        versioned store's ``tx`` when one is supplied.
        """
        ...


__all__ = [
    "CARRY_FORWARD",
    "PRESET_INPUT_MAP_ANNOTATION",
    "PRESET_KIND",
    "PRESET_NAME_PATTERN",
    "PRESET_OUTPUT_MAP_ANNOTATION",
    "CarryForward",
    "PresetActivationCascade",
    "PresetActiveVersionMovedError",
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
