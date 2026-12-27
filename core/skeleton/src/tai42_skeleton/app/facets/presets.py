"""The presets/tool-meta/versioning/backup facades."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.presets import CARRY_FORWARD

from .base import _Facet

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from fastmcp.tools import Tool
    from tai42_contract.backup import BackupSectionInfo, BackupSectionReport
    from tai42_contract.manifest import ExtensionElement
    from tai42_contract.ownership import OwnershipAct
    from tai42_contract.presets import (
        CarryForward,
        PresetActivationCascade,
        PresetBody,
        PresetInputSchemaSupport,
        PresetOwnership,
        PresetSeed,
        PresetStore,
        PresetWriteValidator,
    )
    from tai42_contract.states import StateBinding
    from tai42_contract.template import TemplatedText
    from tai42_contract.tool_meta import ToolMetaStore
    from tai42_contract.versioning import VersionedStore

    from tai42_skeleton.app.route_registry import RouteAction


class VersioningFacet(_Facet):
    """``app.versioning`` — the generic versioned-document store (``AppVersioning``)."""

    @property
    def store(self) -> VersionedStore:
        """The generic versioned-document store."""
        return self._app._versioned_store


class PresetsFacet(_Facet):
    """``app.presets`` — the preset bind kernel + the typed store view (``AppPresets``)."""

    async def bind(
        self,
        base_tool: str,
        fixed_kwargs: dict[str, Any],
        *,
        name: str,
        description: str = "",
        output_schema: TemplatedText | dict[str, Any] | None = None,
        input_schema: TemplatedText | dict[str, Any] | None = None,
        input_map: TemplatedText | str | None = None,
        output_map: TemplatedText | str | None = None,
    ) -> Tool:
        """Bind ``base_tool`` with ``fixed_kwargs`` as a live tool named ``name`` and return it."""
        return await self._app._preset_bind(
            base_tool,
            fixed_kwargs,
            name=name,
            description=description,
            output_schema=output_schema,
            input_schema=input_schema,
            input_map=input_map,
            output_map=output_map,
        )

    async def create(
        self,
        name: str,
        base_tool: str,
        description: str,
        fixed_kwargs: dict[str, Any],
        *,
        input_schema: TemplatedText | dict[str, Any] | None = None,
        output_schema: TemplatedText | dict[str, Any] | None = None,
        input_map: TemplatedText | str | None = None,
        output_map: TemplatedText | str | None = None,
        extensions: list[list[ExtensionElement]] | None = None,
        state_binding: StateBinding | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a preset in-process, returning the record view the HTTP create door returns.

        Shared response builder — the two doors cannot drift. Runs the identical content path: the ordered
        name pre-checks, combo/schema/bind validation, input-schema support, the base tool's write validator,
        store write THEN register, one ``list_changed``, and the rebind fan-out.

        The caller-authorization tier fence is OFF: the registration-tier fence belongs to
        the HTTP doors, where it authorizes a request principal. An in-process caller
        authorizes its own callers and passes only the base tools it is entitled to author,
        so there is no request principal to fence here — ``enforce_tier`` is ``False`` while
        every content check stays on.
        """
        from tai42_skeleton.operations.presets import _create_preset_core, _create_response
        from tai42_skeleton.presets.store import stored_preset_ownership

        combos = extensions or []
        record, report, cross = await _create_preset_core(
            name,
            base_tool,
            description,
            fixed_kwargs,
            combos,
            output_schema,
            input_schema,
            input_map=input_map,
            output_map=output_map,
            state_binding=state_binding,
            tags=tags,
            enforce_tier=False,
        )
        return _create_response(
            name,
            base_tool,
            description,
            combos,
            output_schema,
            input_schema,
            input_map=input_map,
            output_map=output_map,
            active_version=record.active_version,
            ownership=stored_preset_ownership(record),
            report=report,
            cross=cross,
        )

    async def save_version(
        self,
        name: str,
        *,
        fixed_kwargs: dict[str, Any] | None = None,
        input_schema: TemplatedText | dict[str, Any] | CarryForward | None = CARRY_FORWARD,
        output_schema: TemplatedText | dict[str, Any] | None = None,
        output_schema_provided: bool = False,
        input_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD,
        output_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD,
        description: str | None = None,
        extensions: list[list[ExtensionElement]] | None = None,
        state_binding: StateBinding | CarryForward | None = CARRY_FORWARD,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Save a new preset version in-process, returning the version row the HTTP save door returns.

        Shared response builder — the two doors cannot drift. Omitted fields carry the active value forward
        (``input_schema``, ``input_map`` and ``output_map`` via the ``CARRY_FORWARD`` sentinel;
        ``output_schema`` only when ``output_schema_provided`` is ``True``).

        The tier fence is OFF for the reason :meth:`create` states — the registration-tier
        fence authorizes a request principal at the HTTP doors, and an in-process caller
        authorizes its own callers and passes only the base tools it may author — while
        every content check stays on.
        """
        from tai42_skeleton.operations.presets import _save_version_core, _save_version_response

        row, report, notes = await _save_version_core(
            name,
            fixed_kwargs=fixed_kwargs,
            extensions=extensions,
            output_schema=output_schema,
            output_schema_provided=output_schema_provided,
            description=description,
            input_schema=input_schema,
            input_map=input_map,
            output_map=output_map,
            state_binding=state_binding,
            tags=tags,
            enforce_tier=False,
        )
        return _save_version_response(row, report, notes)

    def register_write_validator(self, base_tool: str, validator: PresetWriteValidator) -> None:
        """Register ``validator`` as the preset write validator for ``base_tool``."""
        return self._app._write_validator_registry.register(base_tool, validator)

    def register_activation_cascade(self, base_tool: str, cascade: PresetActivationCascade) -> None:
        """Register ``cascade`` as an activation cascade of the presets over ``base_tool``."""
        return self._app._activation_cascade_registry.register(base_tool, cascade)

    def register_input_schema_support(self, base_tool: str, support: PresetInputSchemaSupport) -> None:
        """Register ``support`` as the input-schema support for ``base_tool``."""
        return self._app._input_schema_support_registry.register(base_tool, support)

    def input_schema_support(self, base_tool: str) -> PresetInputSchemaSupport | None:
        """Return ``base_tool``'s registered input-schema support, or ``None`` when none is registered."""
        return self._app._input_schema_support_registry.get(base_tool)

    def register_registration_tier(self, base_tool: str, tier: RouteAction) -> None:
        """The authoring-side name for the tier registry :meth:`ToolsFacet.register_tier` writes.

        The SAME registry object, so a tier declared through either name gates both authoring a preset
        over the base tool and running it.
        """
        return self._app._registration_tier_registry.register(base_tool, tier)

    def registration_tier(self, base_tool: str) -> RouteAction | None:
        """Return the registration tier declared for ``base_tool``, or ``None`` when none is declared."""
        return self._app._registration_tier_registry.get(base_tool)

    def register_seed(self, seed: PresetSeed) -> None:
        """Register a preset seed applied at startup and on reload."""
        return self._app._seed_registry.register(seed)

    def seeds(self) -> list[PresetSeed]:
        """Every declared preset seed.

        Skeleton-only — the startup/reload seed applier consults it, so it is not on the ``AppPresets``
        protocol (the register-only seam), the same precedent :meth:`write_validator` sets.
        """
        return self._app._seed_registry.all()

    def write_validator(self, base_tool: str) -> PresetWriteValidator | None:
        """The registered write validator for ``base_tool``, or ``None`` when none is registered.

        Skeleton-only — the preset write path consults it, so it is not on the ``AppPresets`` protocol
        (the precedent :meth:`list_active_bodies` sets).
        """
        return self._app._write_validator_registry.get(base_tool)

    def activation_cascades(self, base_tool: str) -> list[PresetActivationCascade]:
        """The activation cascades registered for ``base_tool``, in registration order.

        Skeleton-only — the doors that change an active version consult it, so it is not on the
        ``AppPresets`` protocol (the precedent :meth:`write_validator` sets).
        """
        return self._app._activation_cascade_registry.for_base_tool(base_tool)

    @property
    def store(self) -> PresetStore:
        """The preset document store."""
        return self._app._preset_store

    async def list_active_bodies(self) -> dict[str, PresetBody]:
        """Every stored preset's active body, keyed by name.

        The body-only projection of :meth:`list_active_versioned_bodies`: its one store query and its
        store gate, so a deployment with no skeleton database answers ``{}``.
        """
        return {name: body for name, (_version, body) in (await self.list_active_versioned_bodies()).items()}

    async def list_active_versioned_bodies(self) -> dict[str, tuple[int, PresetBody]]:
        """Every stored preset's ``(active_version, active_body)``, keyed by name — one batched JOIN read.

        The one read of the stored-preset population and its one store gate: a deployment with no
        skeleton database has no stored presets, so it answers ``{}`` and opens no store. A configured
        store that cannot be read raises. The version pointer and its body are captured TOGETHER (never
        a skewed second read). Reached through the concrete ``_versioned_store``.
        """
        from tai42_kit.db import component_store_configured

        from tai42_skeleton.db import SKELETON_COMPONENT
        from tai42_skeleton.presets.store import stored_preset_body

        if not component_store_configured(SKELETON_COMPONENT):
            return {}
        raw = await self._app._versioned_store.list_active_version_and_body("preset")
        return {name: (version, stored_preset_body(body)) for name, (version, body) in raw.items()}

    async def list_version_bodies(self) -> dict[str, list[tuple[int, PresetBody]]]:
        """Every version's ``(version, body)`` of every stored preset, keyed by name, oldest first — one read.

        Every version a rollback could re-activate, read in one batched JOIN. A deployment with no
        skeleton database has no stored presets, so it answers ``{}`` and opens no store; a configured
        store that cannot be read raises. Reached through the concrete ``_versioned_store``.
        """
        from tai42_kit.db import component_store_configured

        from tai42_skeleton.db import SKELETON_COMPONENT
        from tai42_skeleton.presets.store import stored_preset_body

        if not component_store_configured(SKELETON_COMPONENT):
            return {}
        raw = await self._app._versioned_store.list_every_version_body("preset")
        return {
            name: [(version, stored_preset_body(body)) for version, body in versions] for name, versions in raw.items()
        }

    async def get_active_versioned_body(self, name: str) -> tuple[int, PresetBody]:
        """One preset's ``(active_version, active_body)``, read TOGETHER in one JOIN.

        The version-aware sibling of ``store.get_active_body`` used by the edit-reload
        path so the freshly-active version is retained beside the body it re-binds.
        Maps the generic store's ``DocumentNotFoundError`` to
        :class:`~tai42_contract.presets.errors.PresetNotFoundError`, mirroring
        :class:`~tai42_skeleton.presets.store.PresetStoreView`. Reached through the
        concrete ``_versioned_store``.
        """
        from tai42_contract.presets.errors import PresetNotFoundError
        from tai42_contract.versioning.errors import DocumentNotFoundError

        from tai42_skeleton.presets.store import stored_preset_body

        try:
            version, body = await self._app._versioned_store.get_active_version_and_body("preset", name)
        except DocumentNotFoundError as exc:
            raise PresetNotFoundError(name) from exc
        return version, stored_preset_body(body)

    async def used_by(self, name: str) -> list[str]:
        """The other presets whose active bodies compose preset ``name`` as a tool, sorted.

        Reads the active preset population once and builds the ``used_by`` map over it (the shared
        reference collector, self excluded, intersected with the population), so it answers "which
        saved presets depend on this one" for a rename/delete dependents pass. Raises
        :class:`~tai42_contract.presets.errors.PresetNotFoundError` for a name that is not a known
        preset — never a silent empty list for an unknown name.
        """
        from tai42_contract.presets.errors import PresetNotFoundError

        from tai42_skeleton.operations.reference_graph import _reference_maps

        bodies = await self.list_active_bodies()
        if name not in bodies:
            raise PresetNotFoundError(name)
        _uses, used_by = await _reference_maps(bodies)
        return used_by[name]

    async def reached(self, name: str, act: OwnershipAct) -> PresetOwnership:
        """Preset ``name``'s ownership record once the one check lets the acting principal do ``act`` on it."""
        from tai42_skeleton.operations.presets.ownership import reached_preset

        return await reached_preset(name, act)

    async def set_version_tags(self, name: str, version: int, tags: list[str]) -> None:
        """Replace the per-version ``tags`` annotation of one preset version.

        Tags are labels on an immutable version body, not content — this edits the
        annotation only and never rebinds the live tool. Reached through the
        concrete ``_versioned_store`` (the ``set_version_tags`` UPDATE is a
        concrete-store member, not on the ``VersionedStore`` protocol), the same
        precedent as :meth:`list_active_versioned_bodies`. Raises
        :class:`~tai42_contract.versioning.errors.DocumentVersionNotFoundError` for an
        unknown preset or version.
        """
        await self._app._versioned_store.set_version_tags("preset", name, version, tags)


class ToolMetaFacet(_Facet):
    """``app.tool_meta`` — the tool-metadata overlay (folders + per-tool rows).

    The ``tai42_contract.app.AppToolMeta`` namespace: the ``store`` view plus the in-process ``patch``
    edit seam.
    """

    @property
    def store(self) -> ToolMetaStore:
        """The tool-metadata overlay store."""
        return self._app._tool_meta_store

    async def patch(
        self,
        tool_name: str,
        *,
        tags: list[str] | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        """Patch a tool's overlay row in-process, returning the record the HTTP PATCH door returns.

        The same operation, so validation is identical: an unknown ``folder_id`` is the same loud error.
        Only the arguments given are written: ``folder_id`` places the tool, and a ``tags`` list REPLACES
        the whole tag set (the door's merge-patch semantic — array values are set replacements, never
        merges). ``tags=None`` leaves the tag set untouched; ``folder_id=None`` leaves the placement
        untouched.
        """
        from tai42_skeleton.operations.tool_meta import upsert_tool_meta

        patch: dict[str, Any] = {}
        if tags is not None:
            patch["tags"] = tags
        if folder_id is not None:
            patch["folder_id"] = folder_id
        return await upsert_tool_meta(tool_name, patch)


class BackupFacet(_Facet):
    """``app.backup`` — the named backup-section registry (``AppBackup``)."""

    def register_section(
        self, name: str, exporter: Callable[[], Any], importer: Callable[[Any], Any], *, secret: bool = False
    ) -> None:
        """Register a named backup section with its ``exporter`` and ``importer``."""
        return self._app._backup_registry.register_section(name, exporter, importer, secret=secret)

    def sections(self) -> list[BackupSectionInfo]:
        """Return the info for every registered backup section."""
        return self._app._backup_registry.sections()

    def export_section(self, name: str) -> Any:
        """Export the backup section named ``name``."""
        return self._app._backup_registry.export_section(name)

    async def import_section(self, name: str, payload: Any) -> BackupSectionReport:
        """Import ``payload`` into the backup section named ``name``, returning the validated report."""
        return await self._app._backup_registry.import_section(name, payload)
