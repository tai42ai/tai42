"""Versioned-authoring facets: the versioned-document store, presets, and the tool-meta overlay."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from tai42_contract.app.facets.routing import RouteAction
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets import (
    CARRY_FORWARD,
    CarryForward,
    PresetActivationCascade,
    PresetBody,
    PresetInputSchemaSupport,
    PresetOwnership,
    PresetSeed,
    PresetStore,
    PresetWriteValidator,
)
from tai42_contract.states.binding import StateBinding
from tai42_contract.versioning import ActiveVersion, VersionedStore

if TYPE_CHECKING:
    from fastmcp.tools import Tool

    from tai42_contract.manifest import ExtensionElement
    from tai42_contract.template import TemplatedText
    from tai42_contract.tool_meta import ToolMetaStore


@runtime_checkable
class AppVersioning(Protocol):
    """The generic versioned-document store namespace (``app.versioning``).

    This is the platform persistence primitive — append-only versions + an active
    pointer + rollback over an opaque JSON body, read back as it was written,
    discriminated by ``kind``. Direct
    consumers (e.g. AC policies under ``kind="ac_policy"``) reach it here; presets
    reach it through :class:`AppPresets`, never as a new kind.
    """

    @property
    def store(self) -> VersionedStore:
        """The append-only versioned-document store backing this namespace."""
        ...


@runtime_checkable
class AppPresets(Protocol):
    """The presets namespace (``app.presets``) — the typed view + the bind kernel.

    ``store`` is the :class:`~tai42_contract.presets.PresetStore`-typed view over
    ``app.versioning.store`` (``kind="preset"``). ``bind`` is the kernel BOTH tiers
    (ephemeral and versioned) build their live tool through, so its typed-schema
    behavior reaches both.
    """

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
        conversions: list[ConversionLine] | None = None,
    ) -> Tool:
        """Return a FastMCP tool transform of ``base_tool`` as a new named tool.

        Built in ONE ``Tool.from_tool`` call: each ``fixed_kwargs`` key is baked as
        a HIDDEN, FIXED constant (removed from the exposed schema; a caller that
        passes it is rejected — it cannot be overridden at runtime) while the
        REMAINING arguments keep the base tool's real typed schema (names, types,
        descriptions). An ``input_schema`` becomes the exposed input contract; an
        ``input_map`` (jq, which needs the ``input_schema``) maps the caller's object
        to the base tool's arguments, merged with ``fixed_kwargs``. An ``output_map``
        (jq) maps the base tool's result, and an ``output_schema`` (an object JSON
        Schema) validates what the caller receives. ``conversions`` are the pairs of formats
        the caller's files are converted by, their outcomes readable in the ``input_map`` as
        ``$converted``. ``bind`` is async because it must resolve the base ``Tool`` object
        (via ``app.tools.get_tool(base_tool)``) to feed the transform.
        """
        ...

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
        conversions: list[ConversionLine] | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a versioned preset in-process and return its record view.

        The in-process authoring seam beside the HTTP create door: it runs the same
        content path (name pre-checks, combo/schema/bind validation, input-schema
        support, the base tool's write validator, store write THEN register, and the
        rebind fan-out) and returns the same record shape, so the two doors cannot drift.
        A body its base tool cannot accept, a colliding name, or an ``input_schema`` over
        a base tool with no registered support is a loud error that persists nothing. The
        caller-authorization tier fence is OFF — the registration-tier fence authorizes a
        request principal at the HTTP doors; an in-process caller authorizes its own callers
        and passes only the base tools it is entitled to author — while every content check
        stays on.
        """
        ...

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
        conversions: list[ConversionLine] | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Save a new version of an existing preset in-process and return the version row.

        The in-process sibling of the HTTP save-version door, running the identical
        content path and returning the same shape. Omitted fields carry the active
        value forward (``input_schema``, ``input_map`` and ``output_map`` via the
        ``CARRY_FORWARD`` sentinel); an empty ``conversions`` list clears the active one.
        With ``output_schema_provided`` ``False`` the active version's ``output_schema`` is
        kept, whatever ``output_schema`` holds; with it ``True`` the given one is stored,
        ``None`` clearing it. A body that
        cannot bind is a loud error that commits nothing; the tier fence is OFF for the
        reason :meth:`create` states.
        """
        ...

    def register_write_validator(self, base_tool: str, validator: PresetWriteValidator) -> None:
        """Register the write validator for ``base_tool`` (one per base tool; duplicate registration raises).

        A base-tool plugin calls this through the ``tai42_app`` handle when its tool
        module loads. The validator is given the preset's name and the body. It runs on
        every write that persists a body — create / save-version / rollback — and in
        the dry-run ``validate`` verdict, so a body its base tool cannot accept is a
        loud 400 that never persists. A base tool with no registered validator gets no
        extra check.
        """
        ...

    def register_activation_cascade(self, base_tool: str, cascade: PresetActivationCascade) -> None:
        """Register a :data:`~tai42_contract.presets.PresetActivationCascade` for the presets over ``base_tool``.

        A base-tool plugin that keeps records beside its presets calls this through the ``tai42_app``
        handle when its module loads. The cascade runs on every change of the active version of a preset
        over ``base_tool`` — a save, a rollback, a restore that gives a live preset another active text —
        once the version is active, which a save and a rollback have bound fleet-wide by then and a restore
        has not; the lines it returns are the ``notes`` of the
        door's answer. Several cascades may be registered for one base tool; the same cascade twice raises
        loudly. The write validator (:meth:`register_write_validator`) judges a body before it persists and
        has no side effect; the activation cascade acts after, and its failure leaves the version active.
        """
        ...

    def register_input_schema_support(self, base_tool: str, support: PresetInputSchemaSupport) -> None:
        """Declare that ``base_tool`` ACCEPTS a per-preset input schema (one per base tool; duplicate raises).

        A base-tool plugin calls this through the ``tai42_app`` handle when its tool
        module loads. A preset that sets an ``input_schema`` over a base tool with no
        registered support is a loud authoring error at the shared preset-authoring
        chokepoint, never a silently-ignored schema.
        """
        ...

    def input_schema_support(self, base_tool: str) -> PresetInputSchemaSupport | None:
        """The input-schema support ``base_tool`` declared, or ``None`` if it declared none.

        When ``None``, the base tool's typed schema is fixed.
        """
        ...

    def register_registration_tier(self, base_tool: str, tier: RouteAction) -> None:
        """Declare the authz tier required to author a preset over ``base_tool`` (one per base tool).

        Governs create/save/rollback/rename; duplicate registration raises.
        Default authoring is the presets' own ``write`` action; a base tool with no
        declaration keeps that default. A base tool declaring ``fenced`` requires the
        admin fence to author a preset over it. The shared preset-authoring chokepoint
        reads this and enforces it BEFORE any store write on every authoring door.
        """
        ...

    def registration_tier(self, base_tool: str) -> RouteAction | None:
        """The authoring authz tier of the tool ``base_tool`` settles on, or ``None`` if none is declared.

        When ``None``, authoring keeps the presets' default ``write`` action.
        """
        ...

    async def get_active_versioned_body(self, name: str) -> ActiveVersion[PresetBody]:
        """One preset's active version, its body and its record's identity, read TOGETHER in one query.

        The version-aware sibling of ``store.get_active_body``: it captures the record, its active
        version pointer and the body it points at atomically, so a consumer that needs the version
        beside the body never risks a skewed second read across a concurrent activation. Raises
        :class:`~tai42_contract.presets.errors.PresetNotFoundError` for an unknown preset.
        """
        ...

    async def used_by(self, name: str) -> list[str]:
        """The other presets whose active bodies compose preset ``name`` as a tool, sorted.

        Computed over the active preset population (a body's composed tool names intersected with
        the population, self excluded), so it answers "which saved presets depend on this one" for a
        rename/delete dependents pass. Raises
        :class:`~tai42_contract.presets.errors.PresetNotFoundError` for a name that is not a known
        preset.
        """
        ...

    async def reached(self, name: str, act: OwnershipAct) -> PresetOwnership:
        """Preset ``name``'s ownership record once the acting principal may do ``act`` on it.

        For a plugin that keeps something of its own beside a preset, so its doors follow the
        preset's owner and shares. Raises
        :class:`~tai42_contract.ownership.RecordOutOfReachError` for an act the principal does
        not reach, and the same for a name no preset holds, and
        :class:`~tai42_contract.ownership.RecordDisabledError` for a use of a disabled preset
        and a sharee's read of one.
        """
        ...

    def register_seed(self, seed: PresetSeed) -> None:
        """Declare a default preset the platform seeds at import time.

        A plugin calls this through the ``tai42_app`` handle when its module loads.
        The declared seeds are applied by the startup/reload seed applier. A name no
        record holds gets the seed's preset. The record a seed's create wrote, still
        under the name it wrote it under (:attr:`~tai42_contract.presets.PresetOwnership.seeded_as`),
        is the module's own and is left untouched. Any other record under the name
        moves, whoever owns it, to the displaced key ``<name>~<n>`` — ``<n>`` the least
        from 1 no record holds — where it is conflicted until its owner renames or
        deletes it, and the seed's preset takes the name. A name a bound tool holds is
        refused to the seed, and no record moves. Declaring two seeds
        under the same ``name`` raises loudly — a silent overwrite could drop one
        plugin's default under another's.
        """
        ...

    @property
    def store(self) -> PresetStore:
        """The typed preset view over ``app.versioning.store`` (``kind="preset"``)."""
        ...


@runtime_checkable
class AppToolMeta(Protocol):
    """The tool-metadata namespace (``app.tool_meta``) — the organizational overlay over any live tool.

    The overlay is a folder tree plus a per-tool row (display name, folder
    placement, tags, badges, a hidden override).
    ``store`` is the :class:`~tai42_contract.tool_meta.ToolMetaStore` view the routes
    and the preset lifecycle cascade read and write. ``patch`` is the in-process edit
    seam beside the HTTP PATCH door.
    """

    @property
    def store(self) -> ToolMetaStore:
        """The tool-metadata overlay store the routes and preset cascade read and write."""
        ...

    async def patch(
        self,
        tool_name: str,
        *,
        tags: list[str] | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        """Patch a tool's overlay row in-process and return its record.

        The in-process sibling of the HTTP PATCH door, running the same operation so
        validation is identical (an unknown ``folder_id`` is a loud error). Only the
        arguments given are written: ``folder_id`` places the tool, and a ``tags`` list
        REPLACES the whole tag set (array values are set replacements, not merges).
        ``tags=None`` leaves the tag set untouched; ``folder_id=None`` leaves the
        placement untouched.
        """
        ...
