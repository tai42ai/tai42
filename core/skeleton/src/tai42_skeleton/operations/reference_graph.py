"""The preset reference graph.

The one walk over a kwargs blob (every name it composes, as registry references), the
references a typed value and the settings name through it, the uses / used_by maps every
stored walk builds from it, and the stored conversation routes and those bound to a preset.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from pydantic import TypeAdapter, ValidationError
from tai42_contract.conversations import TargetConversationConfig
from tai42_contract.conversations.routes import ConversationRoute
from tai42_contract.presets import PRESET_KIND, PresetBody
from tai42_contract.tools import ComposedToolRef, TemplateRef
from tai42_kit.model_refusals import refusals_text
from tai42_kit.template.stored_names import stored_ids_named
from tai42_kit.typed_stored_refs import TemplatedTextAt, ToolCall, typed_stored_refs

from tai42_skeleton.access_control.feature_reach import readable_feature_tags
from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.record_reach import names_in_reach
from tai42_skeleton.operations.reference_check import RegistryReference, as_template_ref, assert_references_resolve
from tai42_skeleton.presets.definition import preset_schema_refs
from tai42_skeleton.template.stored_refs import StoredRefSetting, stored_ref_settings
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.template_slots import annotated_stored_refs

logger = logging.getLogger(__name__)

# A walk that descends deeper than this refuses the blob: an in-process blob can hold a cycle.
MAX_REFERENCE_DEPTH = 32

# The ``code`` a stored walk's 500 carries when an active preset body cannot be walked.
STORED_PRESET_UNREADABLE = "stored-preset-unreadable"

# The ``code`` a holder check's 500 carries when a setting of the deployment cannot be walked.
STORED_SETTING_UNREADABLE = "stored-setting-unreadable"


class ReferenceShapeError(ValueError):
    """A kwargs blob is off the shape its target reads names from; the text is value-free."""


class ExtractorFaultError(RuntimeError):
    """A base tool's ``tool_refs`` or ``template_refs`` extractor broke its contract: a plugin fault."""


def base_reference(base_tool: str) -> RegistryReference:
    """A preset's base tool as a reference the check resolves."""
    return RegistryReference("base tool", base_tool)


def body_head_references(body: PresetBody) -> list[RegistryReference]:
    """A preset body's base tool and its schema ids: the references checked before any render.

    A map is checked by its render alone, which passes over an absent file named under ``ignore missing``.
    """
    return [
        base_reference(body.base_tool),
        *(RegistryReference("stored id", ref.id, "template", ref.site) for ref in preset_schema_refs(body)),
    ]


def settled_target(name: str) -> str | None:
    """The tool a blob handed to ``name`` is read over, or ``None`` when no leg reads it.

    A registered preset settles through its base, as the run does, until a name that is
    not a preset (a base tool, an extension branch tool, or an unserved name the
    caller's own reference refuses). A preset with an authored input settles on ``None``:
    the run validates the blob against the authored schema and the preset routes it, never
    handing it to its base as given.
    """
    presets = instance.app.preset_manager
    seen: list[str] = []
    current = name
    while presets.is_registered(current):
        if current in seen:
            raise ReferenceShapeError(f"preset {name!r} settles through a cycle: {' > '.join([*seen, current])}")
        seen.append(current)
        spec = presets.get_spec(current)
        if spec.input_schema is not None:
            return None
        current = spec.base_tool
    return current


def _at(site: str | None, text: str) -> str:
    return f"at {site}: {text}" if site is not None else text


def _joined(*parts: str | None) -> str | None:
    present = [part for part in parts if part]
    return " > ".join(present) if present else None


def _too_deep(where: str, site: str | None) -> ReferenceShapeError:
    return ReferenceShapeError(_at(site, f"{where} nests more than {MAX_REFERENCE_DEPTH} levels deep"))


def _extracted_entries[Entry](
    base: str,
    label: str,
    entry_type: type[Entry],
    extractor: Callable[[dict[str, Any]], Iterable[Any]],
    kwargs: dict[str, Any],
    prefix: str | None,
) -> list[Entry]:
    """A declared extractor's call: its entries, a ``ValueError`` as a shape refusal, anything else a plugin fault."""
    try:
        entries = list(extractor(kwargs))
    except ValueError as exc:
        raise ReferenceShapeError(_at(prefix, str(exc))) from exc
    except Exception as exc:
        fault = ExtractorFaultError(f"{label} extractor of base tool {base!r} raised {type(exc).__name__}")
        logger.exception("%s", fault)
        raise fault from exc
    for entry in entries:
        if not isinstance(entry, entry_type):
            fault = ExtractorFaultError(
                f"{label} extractor of base tool {base!r} returned a {type(entry).__name__} entry, "
                f"not a {entry_type.__name__}"
            )
            logger.error("%s", fault)
            raise fault
    return entries


async def _template_references(
    base: str, kwargs: dict[str, Any], site: str | None, place: str | None, depth: int
) -> list[RegistryReference]:
    """Leg (ii): the names the blob's stored-reference slots hold: the base's declared extractor, else its annotations.

    The annotations' tool calls are read over their tools (:func:`typed_references`).
    """
    extractor = instance.app.tools.template_refs_extractor(base)
    if extractor is not None:
        entries = _extracted_entries(base, "template_refs", TemplateRef, extractor, kwargs, _joined(site, place))
        return [
            RegistryReference("stored id", entry.id, "template", _joined(site, place, entry.site)) for entry in entries
        ]
    try:
        items = await annotated_stored_refs(base, kwargs)
    except ValueError as exc:
        raise ReferenceShapeError(_at(_joined(site, place), str(exc))) from exc
    return await typed_references(items, _joined(site, place), depth=depth)


async def _tool_call_references(
    tool: str, tool_kwargs: dict[str, Any], site: str | None, depth: int
) -> list[RegistryReference]:
    """A composed call: its tool, then every name the ``tool_kwargs`` it passes compose, over that tool."""
    return [
        RegistryReference("composed tool", tool, "tool", site),
        *await kwargs_references(tool, tool_kwargs, "tool_kwargs", site, depth=depth + 1),
    ]


async def typed_references(
    items: Sequence[TemplatedTextAt | ToolCall], site: str | None, *, depth: int = 0
) -> list[RegistryReference]:
    """The references a typed walk's items name, each at its path under ``site``, in order.

    Each stored id a templated text names is a template reference; a tool call is its tool and its
    kwargs' own references.
    """
    refs: list[RegistryReference] = []
    for item in items:
        if isinstance(item, TemplatedTextAt):
            refs.extend(
                RegistryReference("stored id", resource_id, "template", _joined(site, item.path))
                for resource_id in stored_ids_named(item.text)
            )
        else:
            refs.extend(await _tool_call_references(item.tool, item.kwargs, _joined(site, item.path), depth))
    return refs


async def kwargs_references(
    target: str,
    kwargs: dict[str, Any],
    where: str,
    site: str | None = None,
    *,
    body_root: bool = False,
    depth: int = 0,
) -> list[RegistryReference]:
    """Every name a kwargs blob handed to ``target`` composes, as references, in walk order.

    ``where`` is the blob's place (``fixed_kwargs``, ``tool_kwargs``), ``site`` the chained
    extractor site above it, ``body_root`` set for a preset's own ``fixed_kwargs`` (the
    holder itself, so its place is left out of an extractor entry's site). The legs over
    ``settled_target(target)``, in order:

    - (i) a base declaring a ``tool_refs`` extractor: each entry it yields, then the walk of
      the ``tool_kwargs`` that entry passes, over the entry's tool;
    - (ii) the stored template ids the blob names: the base's declared ``template_refs``
      extractor when it has one, else the ``TemplatedText`` fields of its input annotations
      and, over its tool, each tool call those annotations declare.

    Raises ``ReferenceShapeError`` on a blob off a leg's shape (value-free text, prefixed
    ``at <site>: `` when a site is set) and ``ExtractorFaultError`` on a broken extractor.
    """
    if depth > MAX_REFERENCE_DEPTH:
        raise _too_deep(where, site)
    base = settled_target(target)
    if base is None:
        return []
    refs: list[RegistryReference] = []

    place = where if not body_root else None
    extractor = instance.app.tools.tool_refs_extractor(base)
    if extractor is not None:
        for entry in _extracted_entries(base, "tool_refs", ComposedToolRef, extractor, kwargs, _joined(site, place)):
            chained = _joined(site, place, entry.site)
            refs.extend(await _tool_call_references(entry.name, entry.tool_kwargs or {}, chained, depth))

    refs.extend(await _template_references(base, kwargs, site, place, depth))
    return refs


async def setting_references(setting: StoredRefSetting) -> list[RegistryReference]:
    """Every name ``setting``'s value names, each at its path under the setting's field, in document order.

    A value its type refuses, or one the walk cannot read, raises ``ValueError`` naming the setting
    and each refusal, quoting no value; an extractor fault raises ``ExtractorFaultError``.
    """
    try:
        value = TypeAdapter(setting.annotation).validate_json(setting.raw)
    except ValidationError as exc:
        refusals = refusals_text(setting.annotation, exc)
        raise ValueError(f"setting {setting.env_var} is not a valid value: {refusals}") from exc
    try:
        return await typed_references(list(typed_stored_refs(value, "")), setting.site)
    except ValueError as exc:
        raise ValueError(f"setting {setting.env_var} is not a valid value: {exc}") from exc


async def settings_references(env: Mapping[str, str]) -> list[tuple[StoredRefSetting, list[RegistryReference]]]:
    """Each setting whose type can name stored files that ``env`` gives a value, with its references."""
    return [(setting, await setting_references(setting)) for setting in stored_ref_settings(env)]


async def _unreadable_setting_error(setting: StoredRefSetting, fault: Exception) -> OperationFailedError:
    """The 500 for ``setting``'s walk ``fault``, as the acting caller may read it.

    A caller whose role reads the settings reads its name and the fault, ``code``
    :data:`STORED_SETTING_UNREADABLE`; any other caller reads a 500 that names no setting and quotes
    nothing of it.
    """
    if await readable_feature_tags({holder_kinds.SETTING.tag}):
        text = f"setting {setting.env_var}: {fault}" if isinstance(fault, ExtractorFaultError) else str(fault)
        return OperationFailedError(text, extra={"code": STORED_SETTING_UNREADABLE, "setting": setting.env_var})
    return OperationFailedError(
        "a setting you may not read cannot be read by the reference walk; ask an administrator to correct it"
    )


async def deployment_settings_references(
    env: Mapping[str, str],
) -> list[tuple[StoredRefSetting, list[RegistryReference]]]:
    """:func:`settings_references` of the settings the deployment holds, read to find what they hold.

    The first one the walk cannot read is answered as the 500 of :func:`_unreadable_setting_error`.
    """
    walked: list[tuple[StoredRefSetting, list[RegistryReference]]] = []
    for setting in stored_ref_settings(env):
        try:
            walked.append((setting, await setting_references(setting)))
        except (ValueError, ExtractorFaultError) as exc:
            raise await _unreadable_setting_error(setting, exc) from exc
    return walked


async def kwargs_template_refs(tool: str, kwargs: Mapping[str, Any]) -> list[TemplateRef]:
    """The stored template ids a call of ``tool`` with ``kwargs`` names, in walk order, each at its site."""
    refs = await kwargs_references(tool, dict(kwargs), "kwargs", body_root=True)
    return [as_template_ref(ref) for ref in refs if ref.registry == "template"]


async def body_references(body: PresetBody) -> list[RegistryReference]:
    """Every name a preset body's ``fixed_kwargs`` compose, by :func:`kwargs_references` over its base."""
    return await kwargs_references(body.base_tool, body.fixed_kwargs, "fixed_kwargs", body_root=True)


async def assert_blob_references_resolve(
    head: RegistryReference, target: str, kwargs: dict[str, Any], where: str, *, body_root: bool = False
) -> list[RegistryReference]:
    """A write door's check of the blob it stores for ``target``: answers the blob's references when all resolve.

    ``head`` is the door's own reference (the base, the hook tool, the scheduled tool),
    resolved with the blob's. A shape refusal or any unresolved name is a 400; an extractor
    fault is a 500.
    """
    try:
        refs = await kwargs_references(target, kwargs, where, body_root=body_root)
    except ReferenceShapeError as exc:
        raise BadRequestError(str(exc)) from exc
    except ExtractorFaultError as exc:
        raise OperationFailedError(str(exc)) from exc
    await assert_references_resolve([head, *refs])
    return refs


class StoredPresetUnreadableError(OperationFailedError):
    """A stored preset's active body the reference walk cannot read, rendered for the caller."""


async def _unreadable_body_error(name: str, fault: Exception) -> StoredPresetUnreadableError:
    """The 500 for stored preset ``name``'s walk ``fault``, as the acting caller may read it.

    A caller whose reach holds the row reads its name and the fault, ``code``
    :data:`STORED_PRESET_UNREADABLE`; any other caller reads a 500 that names no row and quotes
    nothing of it.
    """
    if name in await names_in_reach(PRESET_KIND.key, {name}):
        return StoredPresetUnreadableError(
            f"stored preset {name!r}: {fault}", extra={"code": STORED_PRESET_UNREADABLE, "preset": name}
        )
    return StoredPresetUnreadableError(
        "a stored preset you may not read cannot be read by the reference walk; ask its owner to delete it"
    )


async def stored_body_references(name: str, body: PresetBody) -> list[RegistryReference]:
    """Every name stored preset ``name``'s body composes, by :func:`body_references`.

    The one place a stored body's walk fault is answered: a :class:`StoredPresetUnreadableError`
    (:func:`_unreadable_body_error`), so deleting the row clears it.
    """
    try:
        return await body_references(body)
    except (ReferenceShapeError, ExtractorFaultError) as exc:
        raise await _unreadable_body_error(name, exc) from exc


async def _preset_references(name: str, body: PresetBody) -> set[str]:
    """The tool names stored preset ``name``'s active body composes."""
    return {ref.name for ref in await stored_body_references(name, body) if ref.registry == "tool"}


async def _composed_origins(name: str, body: PresetBody) -> set[str]:
    """The tools a preset body composes, each extension branch tool replaced by the base it was produced from.

    A composed extension branch tool of a preset is bound, renamed and removed with that preset, so it
    counts as a reference to the preset itself. The origin is read from the tool registry's record of
    every bound branch (a name it does not know as a branch stays as it is).
    """
    return {instance.app.tools.base_of(composed) for composed in await _preset_references(name, body)}


async def _reference_maps(bodies: dict[str, PresetBody]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The ``uses`` and ``used_by`` maps over ``bodies``, the active presets given, built in one pass.

    ``uses[X]`` is the sorted OTHER names of ``bodies`` X's active body composes as tools,
    directly or through one of their extension branch tools (:func:`_composed_origins`,
    intersected with ``bodies`` so base and foreign tools never appear); ``used_by[X]`` is the
    sorted OTHER names of ``bodies`` whose active bodies compose X. Self is never listed on
    either side. Every name of ``bodies`` is a key on both maps, empty when it has no references.
    """
    population = set(bodies)
    uses: dict[str, set[str]] = {name: set() for name in bodies}
    used_by: dict[str, set[str]] = {name: set() for name in bodies}
    for name, body in bodies.items():
        for referenced in (await _composed_origins(name, body)) & population:
            if referenced == name:
                continue
            uses[name].add(referenced)
            used_by[referenced].add(name)
    return (
        {name: sorted(names) for name, names in uses.items()},
        {name: sorted(names) for name, names in used_by.items()},
    )


class StoredPresets:
    """The stored presets' active bodies, read once, each body's composed tools walked at most once.

    One holder check builds one and asks it about every name it judges. Only active bodies are
    walked: a historical version may still name a tool, judged when it is rolled back. A body's
    walk is kept, its composed tools or its :class:`StoredPresetUnreadableError`, so every later
    ask that reads it answers the same.
    """

    def __init__(self, bodies: Mapping[str, PresetBody]) -> None:
        """Over ``bodies``, the stored active bodies keyed by preset name."""
        self.bodies = bodies
        self._walks: dict[str, set[str] | StoredPresetUnreadableError] = {}

    @classmethod
    async def read(cls) -> StoredPresets:
        """Over the stored presets' active bodies, read now."""
        return cls(await instance.app.presets.list_active_bodies())

    async def _walk(self, name: str) -> set[str] | StoredPresetUnreadableError:
        walk = self._walks.get(name)
        if walk is None:
            try:
                walk = await _preset_references(name, self.bodies[name])
            except StoredPresetUnreadableError as exc:
                walk = exc
            self._walks[name] = walk
        return walk

    async def is_unreadable(self, name: str) -> bool:
        """Whether stored preset ``name``'s active body is one the walk cannot read; ``False`` when none is stored."""
        return name in self.bodies and isinstance(await self._walk(name), StoredPresetUnreadableError)

    async def compositions_of(self, tool: str, *, readable_only: bool = False) -> dict[str, list[str]]:
        """Every OTHER stored preset whose active body composes ``tool``, with the names it composes it by, sorted.

        A reference to one of ``tool``'s extension branch tools counts, named as the branch (a rename
        renames it with ``tool``; its origin is the tool registry's, as :func:`_composed_origins`
        reads it). The preset named ``tool`` is never walked for it. A body the walk cannot read
        raises its error, the first in name order; with ``readable_only`` such bodies are left out
        and the readable ones answer.
        """
        base_of = instance.app.tools.base_of
        compositions: dict[str, list[str]] = {}
        for name in sorted(self.bodies):
            if name == tool:
                continue
            walk = await self._walk(name)
            if isinstance(walk, StoredPresetUnreadableError):
                if readable_only:
                    continue
                raise walk
            names = sorted(composed for composed in walk if base_of(composed) == tool)
            if names:
                compositions[name] = names
        return compositions


async def stored_routes() -> tuple[dict[str, ConversationRoute], int]:
    """Every conversation route keyed by route name, with the count of stored rows that could not be read.

    A deployment without the routes capability holds none.
    """
    from tai42_skeleton.conversations import get_conversations_manager
    from tai42_skeleton.operations import NotSupportedError

    try:
        return await get_conversations_manager().list_routes()
    except NotSupportedError:
        return {}, 0


async def stored_target_configs() -> dict[tuple[str, str], TargetConversationConfig]:
    """Every conversation target config keyed by ``(target kind, target name)``; a non-durable backend holds none.

    A stored row that cannot be read raises.
    """
    from tai42_skeleton.conversations.cache import get_conversations_manager

    manager = get_conversations_manager()
    if not manager.durable:
        return {}
    configs, unreadable = await manager.target_configs.list()
    if unreadable:
        raise RuntimeError(f"{unreadable} stored conversation config(s) could not be read")
    return configs


async def routes_bound_to(names: set[str]) -> dict[str, ConversationRoute]:
    """Every conversation route whose ``tool`` target is one of ``names``, keyed by route name.

    A ``tool``-target route binds a preset as its target; a write that changes or removes the
    preset — or a preset that composes it — can strand it.
    """
    routes, _ = await stored_routes()
    return {
        route.route_name: route
        for route in routes.values()
        if route.target_kind == "tool" and route.target_name in names
    }


async def composing_closure(name: str) -> set[str]:
    """Every preset that transitively COMPOSES ``name`` as a tool, via the ``used_by`` graph (``name`` excluded).

    A new version of ``name`` can break a preset that composes it as a tool, however deeply nested, so a
    route bound to any such composer is re-checked too. Built over the active preset population's
    reference maps; an empty set on a store-less deployment (no active bodies).
    """
    bodies = await instance.app.presets.list_active_bodies()
    _uses, used_by = await _reference_maps(bodies)
    closure: set[str] = set()
    frontier = [name]
    while frontier:
        current = frontier.pop()
        for composer in used_by.get(current, []):
            if composer != name and composer not in closure:
                closure.add(composer)
                frontier.append(composer)
    return closure
