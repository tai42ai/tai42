"""The preset register/reload engine — the skeleton ``PresetManager``.

Turns a preset (a base tool + baked ``fixed_kwargs`` + extension combos) into a
live named tool, and re-registers it whenever the runtime tool registry is
rebuilt. It owns two pieces of process-lifetime state:

* an **authoritative in-memory record map** ``name -> PresetRecord`` of the bound presets, held in
  lockstep with what is actually bound: the body the live tool was built from, the store version
  it was read at and the identity of the stored record. The kernel bakes the ``fixed_kwargs`` as
  hidden ``ArgTransform`` defaults with no readable closure, so a reader of the baked kwargs reads
  them FROM THIS MAP (:meth:`get_spec` / :meth:`baked_kwargs`), never from the tool object;
* the **conflicted records** (:mod:`tai42_skeleton.presets.quarantine`): each stored preset that
  has no live tool here, with the human-readable reason, rather than bricking boot. A name that
  is bound is never conflicted.

The engine NEVER emits ``list_changed`` — routes and startup handlers own that.
It binds/rebinds the live tool from a body it is handed (or reads the ACTIVE
store body on :meth:`reload`); persistence is the route's job.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from tai42_contract.chosen_name import chosen_name_refusal
from tai42_contract.manifest import ExtensionElement
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PRESET_NAME_PATTERN, PresetBody
from tai42_contract.presets.errors import PresetExistsError, PresetNameConflictError, PresetNotFoundError
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolAlreadyRegisteredError
from tai42_kit.ownership import held_name_gone
from tai42_kit.utils.render import SchemaBodyError, TextBodyError, resolve_schema_body

from tai42_skeleton.connectors.providers.registry import list_connectors_staged
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.presets.maps import PresetMapError
from tai42_skeleton.presets.owner_view import texts_owner
from tai42_skeleton.presets.quarantine import ConflictedPresets, PresetRecord, displaced_key_name
from tai42_skeleton.tools.binding.branch import branch_names
from tai42_skeleton.tools.binding.errors import SchemaSignatureError
from tai42_skeleton.tools.binding.schema import schema_signature
from tai42_skeleton.tools.naming import connector_names, prefix_holder

if TYPE_CHECKING:
    from fastmcp.tools import Tool

    from tai42_skeleton.app.server import TaiMCP

logger = logging.getLogger(__name__)

# The contract's preset-name law: a preset name is a live tool name AND a ``{name}`` path segment.
_PRESET_NAME_RE = re.compile(PRESET_NAME_PATTERN)

# The quarantine reason of a stored preset whose name the preset-name law refuses.
_NAME_LAW_REASON = "its name violates the preset-name law"

# The refusal of an ``output_schema`` field beside an extension entry that declares the output shape.
OUTPUT_SCHEMA_EXTENSION_CLASH = (
    "output_schema field conflicts with an explicit output-schema-declaring extension entry; "
    "declare the output shape in exactly one place"
)


def preset_name_refusal(name: str) -> str | None:
    """The preset-name law's refusal text, or None when ``name`` is a valid preset name.

    Beside its own pattern it keeps the rule of every chosen name.
    """
    if _PRESET_NAME_RE.fullmatch(name) is None:
        return f"invalid preset name {name!r}: must match {PRESET_NAME_PATTERN}"
    return chosen_name_refusal("preset", name)


def stored_tool_names(bodies: Mapping[str, PresetBody]) -> dict[str, str]:
    """The preset of each name the stored presets ``bodies`` hold: their own and their branches', bound or not."""
    names = {branch: name for name, body in bodies.items() for branch in branch_names(name, body.extensions)}
    return names | {name: name for name in bodies}


def output_schema_extension_clash(
    extensions: Sequence[Sequence[ExtensionElement]], declares_output_schema: Callable[[ExtensionElement], bool]
) -> str | None:
    """The clash refusal when an extension entry declares the output shape a preset ``output_schema`` also sets.

    ``declares_output_schema`` answers for one entry from the live extension registry (an unknown
    entry raises there).
    """
    for combo in extensions:
        for element in combo:
            if declares_output_schema(element):
                return OUTPUT_SCHEMA_EXTENSION_CLASH
    return None


async def branch_input_schema_error(
    name: str, extensions: Sequence[Sequence[ExtensionElement]], input_schema: TemplatedText | dict[str, Any] | None
) -> str | None:
    """The refusal of an ``input_schema`` the preset's extension branches cannot present, or ``None``.

    A branch of a preset with an input schema presents that schema as named arguments, so with
    extensions the schema must be one :func:`~tai42_skeleton.tools.binding.schema.schema_signature`
    accepts. ``None`` when there are no extensions or no schema; a schema that cannot be rendered is
    refused with its own text. It is rendered with the right of the preset's texts' owner
    (:func:`~tai42_skeleton.presets.owner_view.texts_owner`).
    """
    if not extensions or input_schema is None:
        return None
    try:
        resolved = await resolve_schema_body(f"preset {name!r} input_schema", input_schema, holder=texts_owner(name))
    except SchemaBodyError as exc:
        return str(exc)
    if resolved is None:
        raise AssertionError
    try:
        schema_signature(resolved)
    except SchemaSignatureError as exc:
        return f"input_schema cannot be presented to the preset's extensions: {exc}"
    return None


def preset_base_refusal(base_tool: str, origin: str | None) -> str | None:
    """The refusal of ``base_tool`` as a preset's base, given the preset it is or derives from (``origin``).

    A preset's base must be a tool that is neither a preset nor derived from one (an extension branch a
    preset produces): such a base exists only once that other preset is bound, so a preset over it would
    bind or not depending on load order. ``None`` when ``origin`` is ``None`` (no preset behind it).
    """
    if origin is None:
        return None
    if origin == base_tool:
        return f"base tool {base_tool!r} is itself a preset"
    return f"base tool {base_tool!r} is derived from preset {origin!r}"


class PresetManager:
    """Register/reload engine + authoritative record map + conflicted records."""

    def __init__(self, app: TaiMCP) -> None:
        """Bind the manager to ``app`` and start with no preset bound and none conflicted."""
        self._app = app
        # name -> the record used to BUILD the live tool; written on register, dropped on
        # teardown — so it always mirrors what is bound. Its body, version and identity come
        # from one read, so a run is attributed with exactly the version currently bound.
        self._bound: dict[str, PresetRecord] = {}
        self._conflicted = ConflictedPresets()
        # Per-name serialization: register/reload/remove/reconcile of ONE name
        # hold this lock across their whole teardown+re-register window so two
        # concurrent create/edit ops on the same name never interleave and clobber
        # each other. The lock is NOT reentrant, so the public methods delegate to
        # internal UNLOCKED forms: a path already holding a name's lock never
        # re-acquires it. Entries are not evicted on remove, so create/delete churn over
        # distinct names accretes one tiny lock each — bounded in practice by the
        # operational preset namespace, not by untrusted input.
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    # -- authoritative record map (feeds the run path) ------------------------

    def get_spec(self, name: str) -> PresetBody:
        """Return the active spec of a REGISTERED preset.

        Raises :class:`PresetNotFoundError` if no preset by that name is registered.
        """
        try:
            return self._bound[name].body
        except KeyError:
            raise PresetNotFoundError(name) from None

    def baked_kwargs(self, name: str) -> dict[str, Any]:
        """Return the active baked ``fixed_kwargs`` of a REGISTERED preset.

        Read from the record map, never from the tool object.
        """
        return self.get_spec(name).fixed_kwargs

    def is_registered(self, name: str) -> bool:
        """Whether ``name`` is a live registered preset."""
        return name in self._bound

    def active_version(self, name: str) -> int | None:
        """Return the store active version currently bound for ``name``, or ``None`` if none is registered.

        The run chokepoint reads it to attribute a dispatched preset's run with its
        ``preset-v:`` tag + root version; ``None`` for a non-preset/draft key leaves the run
        unstamped.
        """
        bound = self._bound.get(name)
        return None if bound is None else bound.version

    def bound_record_id(self, name: str) -> int | None:
        """The identity of the stored record the live preset ``name`` was built from.

        ``None`` when no preset of that name is registered, or it was bound from no stored record.
        """
        bound = self._bound.get(name)
        return None if bound is None else bound.record_id

    def registered_names(self) -> frozenset[str]:
        """Every live registered preset name."""
        return frozenset(self._bound)

    def preset_origin(self, tool_name: str) -> str | None:
        """The registered preset ``tool_name`` is or derives from (one of its extension branches), else ``None``.

        A branch's origin is read from the tool registry, which records the base every bound branch
        was produced from.
        """
        if tool_name in self._bound:
            return tool_name
        base = self._app.tools.base_of(tool_name)
        return base if base in self._bound else None

    def base_refusal(self, base_tool: str) -> str | None:
        """Why ``base_tool`` cannot be a preset's base because a registered preset is behind it, else ``None``.

        The base rule every door that authors a preset base shares (see :func:`preset_base_refusal`).
        """
        return preset_base_refusal(base_tool, self.preset_origin(base_tool))

    # -- conflicted records (the ``conflicted`` mechanism) --------------------

    def is_quarantined(self, name: str) -> bool:
        """Return whether ``name`` is a conflicted record's."""
        return name in self._conflicted

    def quarantined_names(self) -> frozenset[str]:
        """Return the name of every conflicted record this worker has read."""
        return self._conflicted.names()

    def quarantine_reason(self, name: str) -> str | None:
        """Return the human-readable reason ``name`` is conflicted, or ``None`` when it is not.

        The ``conflicted_reason`` a preset row carries alongside its ``conflicted`` flag.
        """
        return self._conflicted.reason(name)

    def displaced_from(self, name: str) -> str | None:
        """The name the stored preset ``name`` lost to a tool or a module's seed, or ``None`` when it lost none."""
        return self._conflicted.displaced_from(name)

    def drop_quarantine(self, name: str) -> None:
        """Forget the conflict held for ``name`` with immediate effect.

        Driven by the DELETE route's conflicted branch, so a later create of that name starts clean.
        """
        self._conflicted.drop(name)

    # -- name-collision predicate (wired into the PresetStore view) -----------

    async def name_conflicts(self, name: str) -> bool:
        """Whether ``name`` collides with a LIVE non-preset base tool.

        A preset must never silently shadow a real tool. A name already owned by
        one of OUR presets is not a collision here (a duplicate is caught by the
        create route's registry / store-write checks); a name owned by a foreign
        registered tool is. This checks LIVE (bound) tools; a name merely REQUESTED
        by a manifest tool that is not yet bound is handled at :meth:`register`,
        which clears the stale requested entry before seeding so the preset's own
        combos still bind.
        """
        if name in self._bound:
            return False
        return await self._app.tools.has_tool(name)

    def _is_held_by_another(self, name: str) -> bool:
        """Whether a tool that is not the preset ``name`` is bound under ``name``."""
        return self._app._tool_binding.name_holder(name) not in (None, f"preset {name}")

    # -- register one ---------------------------------------------------------

    async def register(
        self,
        name: str,
        base_tool: str,
        fixed_kwargs: dict[str, Any],
        extensions: Sequence[Sequence[ExtensionElement]],
        description: str = "",
        output_schema: TemplatedText | dict[str, Any] | None = None,
        input_schema: TemplatedText | dict[str, Any] | None = None,
        *,
        input_map: TemplatedText | str | None = None,
        output_map: TemplatedText | str | None = None,
        state_binding: StateBinding | None = None,
        conversions: Sequence[ConversionLine] | None = None,
        version: int = 1,
        record_id: int | None = None,
    ) -> None:
        """Bind ``name`` as a runnable tool from its full spec (public entry).

        Validates the name, takes the per-name lock, and delegates to the internal
        :meth:`_register`. A name already owned by one of OUR presets raises
        :class:`PresetExistsError`; a name held by a foreign live tool raises
        :class:`PresetNameConflictError` — the manager never silently clobbers a
        live tool or sibling preset.

        ``version`` is the store active version this spec was read at and ``record_id`` the
        identity of its stored record, both retained beside the body; the create door passes
        those of the just-created record.
        """
        name_refusal = preset_name_refusal(name)
        if name_refusal is not None:
            raise ValueError(name_refusal)
        body = PresetBody(
            base_tool=base_tool,
            description=description,
            fixed_kwargs=fixed_kwargs,
            extensions=[list(combo) for combo in extensions],
            output_schema=output_schema,
            input_schema=input_schema,
            input_map=input_map,
            output_map=output_map,
            state_binding=state_binding,
            conversions=list(conversions or ()),
        )
        async with self._locks[name]:
            await self._register(name, PresetRecord(record_id=record_id, version=version, body=body))

    async def _register(self, name: str, record: PresetRecord) -> None:
        """Bind ``name`` as a runnable tool from ``record`` — the UNLOCKED core.

        Builds the baked tool through the kernel, seeds the preset's extension COMBOS
        straight into the structured registry in ONE call, then force-registers the
        prebuilt tool past manifest gating. All-or-nothing: a mid-bind failure tears down
        any partial registration and re-raises loudly, so the registry never holds a
        half-bound preset. It only binds the live tool — it never writes the store.

        Self-guards against a clobber: a name already in the record map raises
        :class:`PresetExistsError`, and a name held by a foreign LIVE tool raises
        :class:`PresetNameConflictError`, before any bind. Callers that
        deliberately re-bind an existing name (reload, reconcile) tear the old
        registration down first, so the guard sees a free name.
        """
        if name in self._bound:
            raise PresetExistsError(name)
        if await self._app.tools.has_tool(name):
            raise PresetNameConflictError(name)
        self._commit_registration(name, await self._bake(name, record.body), record)

    async def _bake(self, name: str, body: PresetBody) -> Tool:
        """The live tool of ``body`` under ``name``, built through the kernel (``app.presets.bind``), unregistered."""
        return await self._app.presets.bind(
            body.base_tool,
            body.fixed_kwargs,
            name=name,
            description=body.description,
            output_schema=body.output_schema,
            input_schema=body.input_schema,
            input_map=body.input_map,
            output_map=body.output_map,
            conversions=body.conversions,
        )

    def _commit_registration(self, name: str, tool_obj: Tool, record: PresetRecord) -> None:
        """Seed the combos and force-register the prebuilt ``tool_obj``, then capture the record it is of.

        The SYNCHRONOUS tail of a register/reload.
        Holds no ``await``: the whole registry mutation lands in one loop turn, so a
        run resolving ``name`` on this loop never observes it half-bound between the
        teardown and the re-register (:meth:`reload` tears the old registration down
        immediately before calling this). All-or-nothing: a mid-register failure tears
        down the partial registration and re-raises loudly. A name another tool took while the
        tool was built raises :class:`PresetNameConflictError` with nothing touched.
        """
        if self._app._tool_binding.name_holder(name) is not None:
            raise PresetNameConflictError(name)
        try:
            # Clear any stale registry entry for ``name`` first — the seed below is
            # a no-op when the name is already a requested tool, so honour that
            # "unregister-first" contract here too. Normally a no-op (a fresh preset
            # name is unknown); the one case it clears is a name requested by a
            # manifest tool whose server was down at bind time (present in the
            # registry's requested set but unbound, so it slipped past the
            # bound-only collision guard) — without this its combos would be
            # silently dropped and no branch tool would bind.
            self._app.tools.unregister_tool_info(name)
            # The combos list is the SAME shape the structured registry takes —
            # passed straight through in ONE call (no per-combo loop, no colon
            # form) so ``_tools[name]`` becomes ``[[]] + combos`` and the branch
            # tools bind off the bare runnable.
            self._app.tools.register_tool_info(name, record.body.extensions)
            self._app.tools.tool(tool_obj, force=True)
        except Exception:
            self._remove_registration(name)
            raise
        self._bound[name] = record
        self._conflicted.drop(name)

    # -- reload one (edit path) -----------------------------------------------

    async def reload(self, name: str) -> None:
        """Re-register ``name`` from its store ACTIVE version body after a ``save_version``/``rollback`` committed.

        The new body is READ and its tool BUILT while the live registration is still
        bound; only then is the old base + every branch torn down and the fresh tool
        force-registered — a teardown+register that holds NO ``await`` (see
        :meth:`_commit_registration`). This is the atomicity a concurrent run needs:
        a run resolving ``name`` on this loop (e.g. a backend worker job dispatched
        the instant a version/rollback fan-out lands) sees the OLD tool or the NEW
        tool, never a gap — a rebind never surfaces a spurious ``UnknownToolError``
        for a tool bound both before and after it.

        Never drops the live primitive: the currently-live record is captured before
        teardown and, if the re-register raises, RESTORED so base + branches survive,
        then the error is re-raised loudly. A bind/read failure leaves the live tool
        untouched (it runs before the teardown). The already-committed store bump is
        deliberately NOT unwound — the next reload re-attempts it, and the divergence
        stays loud, never silent.

        A name another tool holds here raises :class:`PresetNameConflictError`, that tool
        untouched. Holds the per-name lock across the whole read+build+swap so two reloads of one
        name serialize.
        """
        async with self._locks[name]:
            await self._rebind(name, await self._read_record(name))

    async def reload_or_quarantine(self, name: str) -> None:
        """Reload ``name`` as :meth:`reload` does, holding it as conflicted where that leaves it with no live tool.

        A sibling worker committed the record, so it stands whatever this worker can bind: the
        failure is raised, and the record reads as conflicted here with its reason.
        """
        async with self._locks[name]:
            record = await self._read_record(name)
            try:
                await self._rebind(name, record)
            except Exception:
                if name not in self._bound:
                    await self._settle(name, record, self._tool_names_here())
                raise

    async def _read_record(self, name: str) -> PresetRecord:
        """The stored record of ``name``, its version, body and identity captured in one read."""
        active = await self._app.presets.get_active_versioned_body(name)
        return PresetRecord(record_id=active.record_id, version=active.version, body=active.body)

    async def _rebind(self, name: str, record: PresetRecord) -> None:
        """Swap the live tool of ``name`` for the one ``record`` makes — the UNLOCKED core of :meth:`reload`."""
        name_refusal = preset_name_refusal(name)
        if name_refusal is not None:
            raise ValueError(name_refusal)
        if self._is_held_by_another(name):
            raise PresetNameConflictError(name)
        # Built BEFORE the teardown, so the swap below yields no loop turn.
        tool_obj = await self._bake(name, record.body)
        captured = self._bound.get(name)
        if captured is not None:
            self._remove_registration(name)
        try:
            self._commit_registration(name, tool_obj, record)
        except Exception:
            if captured is not None:
                await self._register(name, captured)
            raise

    # -- remove one (delete path) ---------------------------------------------

    async def remove(self, name: str) -> None:
        """Let the preset ``name`` go: its base AND every branch tool where it is registered, and its conflict.

        A name no preset is registered under may be another tool's, which stays bound. Takes the
        per-name lock so a delete never races a concurrent register/reload of the same name.
        """
        async with self._locks[name]:
            if name in self._bound:
                self._remove_registration(name)
            self._conflicted.drop(name)

    # -- reconcile after a scoped MCP reload/deregister -----------------------

    async def reconcile_bases(self, affected_bases: set[str]) -> None:
        """Reconcile the presets ``affected_bases`` reach after a scoped MCP reload/deregister bound or let them go.

        Reconciles from the records in memory, never the store. A preset is reached whose base
        tool, name or branch is among them, bound or conflicted: it is put through the
        rehydrate's rule again, so a bound one's ``TransformedTool`` closure tracks the freshly-bound
        base instead of the stale one, a conflicted one whose cause is gone is bound, and one that
        cannot bind is conflicted for its cause. Each name is reconciled under its own
        lock, so a concurrent edit of the same preset never interleaves.
        """
        reached = [
            name
            for name, record in self._records_here().items()
            if not affected_bases.isdisjoint({name, record.body.base_tool, *branch_names(name, record.body.extensions)})
        ]
        tool_names = self._tool_names_here()
        for name in reached:
            async with self._locks[name]:
                record = self._records_here().get(name)
                if record is None:
                    continue
                if name in self._bound:
                    self._remove_registration(name)
                await self._settle(name, record, tool_names)

    def _records_here(self) -> dict[str, PresetRecord]:
        """Every record this worker holds, bound or conflicted, by name."""
        return self._conflicted.records() | self._bound

    def _tool_names_here(self) -> dict[str, str]:
        """The preset of each name the records this worker holds make (:func:`stored_tool_names`)."""
        return stored_tool_names({name: record.body for name, record in self._records_here().items()})

    # -- rehydrate (startup/reload hook body) ---------------------------------

    async def rehydrate(self) -> None:
        """Re-register every VERSIONED preset from the store — the body a startup and reload hook run.

        ``reload_config`` wipes the whole runtime tool registry, so what this worker holds is
        rebuilt from one batched read of every active store body, each put through the one
        rule of :meth:`_settle`. One bad record never aborts the boot. A base absent when its
        preset is read is judged by the names every stored preset makes, so its verdict
        names a preset that produces it whichever order the records load in.
        """
        stored = await self._stored_records()
        self._conflicted.clear()
        for name in list(self._bound):
            if self._app._tool_binding.name_holder(name) != f"preset {name}":
                del self._bound[name]
            elif name not in stored:
                self._remove_registration(name)
        tool_names = stored_tool_names({name: record.body for name, record in stored.items()})
        for name, record in stored.items():
            await self._settle(name, record, tool_names)

    async def _stored_records(self) -> dict[str, PresetRecord]:
        """Every stored preset's record, by name, in one batched read."""
        return {
            name: PresetRecord(record_id=active.record_id, version=active.version, body=active.body)
            for name, active in (await self._app.presets.list_active_versioned_bodies()).items()
        }

    async def stored_presets_changed(self) -> bool:
        """Whether the stored presets, read now, differ from the records this worker holds."""
        return await self._stored_records() != self._records_here()

    async def rehydrate_one(self, name: str) -> None:
        """Put the stored preset ``name``, read now, through the rehydrate's rule again."""
        async with self._locks[name]:
            await self._settle(name, await self._read_record(name), self._tool_names_here())

    async def _settle(self, name: str, record: PresetRecord, tool_names: Mapping[str, str]) -> None:
        """Bind the stored ``record`` under ``name``, or hold it as conflicted for its cause — the UNLOCKED rule.

        Conflicted: a displaced key; a name the name law refuses; a name another tool holds, or a
        module's seed unless this is the record that seed wrote; a base that is missing or a
        preset is behind; a body that cannot bind. A preset already bound from this same body is
        kept without a rebind. ``tool_names`` is the preset of each name the stored presets make.
        """
        taken = displaced_key_name(name)
        if taken is None and preset_name_refusal(name) is None and await self._is_name_taken(name):
            taken = name
        bound = self._bound.get(name)
        if taken is None and bound is not None and bound.body == record.body:
            self._bound[name] = record
            return
        if bound is not None:
            self._remove_registration(name)
        if taken is not None:
            self._conflicted.hold_displaced(name, taken, record)
        else:
            reason = await self._bind_or_reason(name, record, tool_names)
            if reason is None:
                return
            self._conflicted.hold(name, reason, record)
        logger.error("preset %r quarantined: %s", name, self._conflicted.reason(name))

    async def _is_name_taken(self, name: str) -> bool:
        """Whether another tool is bound under ``name``, or a module's seed holds it and did not write its record."""
        if self._is_held_by_another(name):
            return True
        if all(seed.name != name for seed in self._app.presets.seeds()):
            return False
        try:
            ownership = await self._app.presets.store.preset_ownership(name)
        except PresetNotFoundError:
            # Deleted since it was read: no record the seed wrote stands under the name.
            return True
        return ownership.seeded_as != name

    async def _bind_or_reason(self, name: str, record: PresetRecord, tool_names: Mapping[str, str]) -> str | None:
        """Bind ``record`` under the free ``name``; the reason it cannot, or ``None`` once bound.

        A body the extensions cannot present, or whose combos, maps or text bodies are refused,
        reads that refusal; any other failure is logged with its trace.
        """
        body = record.body
        if preset_name_refusal(name) is not None:
            return _NAME_LAW_REASON
        base_reason = self._base_reason(body.base_tool, tool_names)
        if base_reason is not None:
            return base_reason
        try:
            clash = (
                output_schema_extension_clash(body.extensions, self._app._extension_registry.declares_output_schema)
                if body.output_schema is not None
                else None
            )
            if clash is None:
                clash = await branch_input_schema_error(name, body.extensions, body.input_schema)
            if clash is not None:
                return clash
            await self._register(name, record)
        except (PresetMapError, TextBodyError, TaiValidationError, ToolAlreadyRegisteredError) as exc:
            return str(exc)
        except Exception:
            logger.exception("preset %r cannot register", name)
            return "registration failed"
        return None

    def _base_reason(self, base: str, tool_names: Mapping[str, str]) -> str | None:
        """Why ``base`` cannot be a stored preset's base here, or ``None`` when it can.

        A bound base is judged by what bound it, whatever a stored preset is named; an absent one by
        the preset of ``tool_names`` that makes it, then by whether a connector it is served under stands.
        """
        if self._app._tool_binding.name_holder(base) is not None:
            refusal = self.base_refusal(base)
            return None if refusal is None else f"its {refusal}"
        refusal = preset_base_refusal(base, tool_names.get(base))
        if refusal is not None:
            return f"its {refusal}"
        connectors = connector_names(list_connectors_staged(), self._app._require_manifest().mcp)
        if prefix_holder(base, connectors) is not None:
            return f"its base tool {base!r} is not a registered tool"
        return held_name_gone("tool", base)

    # -- internal teardown ----------------------------------------------------

    def _remove_registration(self, name: str) -> None:
        """Drop the base and branch tools of our preset ``name``, its structured-registry entry, and its record.

        The shared teardown for reload, remove, and register rollback.
        """
        branches = self._app.tools.unregister_tool_base(name)
        for branch in branches:
            self._safe_remove(branch)
        self._safe_remove(name)
        self._bound.pop(name, None)

    def _safe_remove(self, name: str) -> None:
        """Remove a bound tool, tolerating a name that was never bound.

        Only ``KeyError`` (the FastMCP provider's "no such tool" for an
        idempotent teardown / a partially-bound register rollback) is tolerated;
        every other failure propagates.
        """
        with contextlib.suppress(KeyError):
            self._app.tools.remove_tool(name)
