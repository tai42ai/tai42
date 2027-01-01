"""Pure manifest-patch functions for a plugin's ``provides`` index.

Side-effect-free functions over a plain manifest dict — no I/O, no app
handle — so each kind of provides item is unit-testable in isolation:
:func:`collisions` (a pre-flight that never mutates), :func:`apply_provides`
(the install patch), :func:`remove_provides` (the uninstall unpatch),
:func:`update_provides` (the update swap: the old spec's references removed, the new
spec's applied, the keys the operator sets on a ``tools``, ``agents`` or ``mcp`` entry
carried onto the new spec's entry of the same module or title) and :func:`revert_provides`
(the reversal of one install or update patch, from the :class:`ProvidesUndo` that patch
returned). :func:`brought_names` reads the names of the one list of tools' and connectors'
names a spec takes, for the caller to ask their holders. All are driven by
:data:`~tai42_contract.plugins.KIND_MANIFEST_BINDINGS`: it names the manifest field
each item kind wires into and the patch shape.

The patch shapes:

- ``config_row`` (``tools``, ``agents``) — one config entry per DISTINCT module,
  ``{"title": <module>, "module": <module>}``, carrying ``connector`` — the id of the
  connector the item ships or uses — where one of the module's items declares one; items of
  one module declaring different connectors are a collision. The title IS the module
  path: deterministic, unique, and the marker that the entry is installer-owned.
- ``module_list`` (``extensions_modules``, ``channel_modules``,
  ``webhook_verifier_modules``, ``lifecycle_modules``, ``routers_modules``,
  ``middlewares_modules``) — the item's module appended to a plain module list.
  ``routers_modules`` is the one ordering-aware case: when the Studio SPA
  catch-all (:data:`~tai42_skeleton.app.route_defaults.STUDIO_SPA_ROUTER`) is
  present in the list, a new router is INSERTED before it rather than appended,
  because the catch-all matches every path and a router registered after it
  serves nothing. The catch-all's last position is a skeleton serving fact, not a
  contract rule; the contract binding stays a plain ``module_list``.
- ``package_list`` (``studio_plugins``) — the item's module, the import package that
  ships the Studio dist, appended to a package-name list.
- ``mcp_entry`` (``mcp``) — a ``{title: item.name, config: item.mcp}`` object
  appended to the manifest ``mcp`` list (an mcp-server item carries transport
  config in ``item.mcp`` and NO module, so the payload is built from
  ``item.name``/``item.mcp``, never ``item.module``), with ``managed`` naming the
  connector an item uses. Deduped by title; a title already taken in the list of tools'
  and connectors' names is a collision, never an overwrite; uninstall removes by title,
  convergently.
- ``skill_entry`` (``skills``) — a ``{name: item.name, version: spec.version, description:
  item.description}`` object appended to the manifest ``skills`` list. Deduped by name; a name
  already present (hand-written or previously installed) is a collision, never an overwrite;
  uninstall removes by name, convergently.
- the connector an item ships, whatever its kind — its installed-connector entry
  appended to the manifest ``connectors`` list (deduped by the connector's ``id``; an
  ``id``, or a server's title made of it, already taken in the list of tools' and connectors'
  names is a collision, never an overwrite; uninstall removes by ``id``). Its
  sub-services' servers are mounted from that entry and write no ``mcp`` entry.
- ``scalar_module`` (``backend_module``, ``sandbox_module``, ``storage_module``,
  ``monitoring_module``) — a single-module slot holding the plugin's TOP-LEVEL
  import package (``item.module`` up to its first dot), never the descriptor's
  impl submodule: the skeleton imports the slot and whitelists every module under
  that package root, so the package ``__init__`` registers the provider and its
  sibling tool/extension modules. A second plugin claiming an occupied slot is a
  collision, as is one spec providing two distinct modules for the same slot.
- ``env_selected`` (``config``) — no manifest field. A DECIDED no-op in all three
  functions: pip install/uninstall IS the whole registration, and activation goes
  through the skeleton's ``TAI_CONFIG_MODE`` naming convention (``file`` is built in;
  any other mode resolves to the installed ``tai42-config-<mode>`` provider, so no
  skeleton-side change is needed to select a newly installed one).

An unknown item kind — contract drift past this repo's bindings — raises
:class:`ManifestBindingError` naming it (a server-side 500), never a silently
skipped item.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, NamedTuple

from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.manifest import MCPServerOwnSettings
from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, PluginItem, PluginSpec, connector_cardinality

from tai42_skeleton.app.route_defaults import STUDIO_SPA_ROUTER
from tai42_skeleton.marketplace.errors import ManifestBindingError, ManifestCollisionError
from tai42_skeleton.marketplace.provides import connector_display_name, declared_connector_id
from tai42_skeleton.tools.naming import as_served, connector_prefixes, name_taken_refusal

# The patch shape of the connectors an item ships: its installed-connector entry.
CONNECTOR_ENTRY = "connector_entry"


class _FieldTargets(NamedTuple):
    """The patch mode for one manifest field and the distinct payloads to apply.

    ``values`` is a per-mode payload union: string modes carry ``list[str]``
    (module paths or the distribution name); ``config_row`` carries the built rows;
    ``mcp_entry`` carries the built ``{title, config}`` dicts; ``skill_entry`` carries the built
    ``{name, version, description}`` dicts; ``connector_entry`` carries the dumped
    installed-connector entries. Each writer branches on ``mode`` before reading
    a payload, so the shapes never mix at one site.
    """

    mode: str
    values: list[Any]


# The item-value derivation the grouping shares between the payload families: a ``data``
# item's whole manifest object, a ``config_row`` item's row, and any other item's string.
def _mcp_entry_payload(item: PluginItem) -> dict[str, Any] | None:
    """The manifest ``mcp`` entry an mcp-server item contributes, or ``None`` for one that serves its connector.

    The ``{title, config}`` wrapper around its transport config, ``managed`` naming the
    connector it uses where it uses one.
    """
    if item.mcp is None:
        return None
    payload: dict[str, Any] = {"title": item.name, "config": item.mcp.model_dump(exclude_none=True)}
    if item.uses_connector is not None:
        payload["managed"] = ConnectorRef(connector_id=item.uses_connector).model_dump(exclude_none=True)
    return payload


def _skill_entry_payload(spec: PluginSpec, item: PluginItem) -> dict[str, Any]:
    """The manifest ``skills`` entry a skill item contributes.

    Its name, the installed spec's version and its description.
    """
    return {"name": item.name, "version": spec.version, "description": item.description}


def _config_row_payload(item: PluginItem, field: str) -> dict[str, Any]:
    """The ``tools``/``agents`` row a module item contributes; a ``tools`` row names the connector it ships or uses.

    Each tool of a ``tools`` row receives its caller's connection of that connector; an ``agents``
    row carries none — an agent kind names its sign-in connector in its own declaration.
    """
    if item.module is None:
        raise AssertionError
    row: dict[str, Any] = {"title": item.module, "module": item.module}
    connector = declared_connector_id(item)
    if connector is not None and field == "tools":
        row["connector"] = connector
    return row


def _string_item_value(item: PluginItem, mode: str) -> str:
    """The manifest string a non-data item contributes.

    The module's TOP-LEVEL import package for a ``scalar_module`` slot (never the descriptor's
    impl submodule, so the loader whitelists every module under the package root), else the
    item's own module.
    """
    if item.module is None:
        raise AssertionError
    if mode == "scalar_module":
        return item.module.partition(".")[0]
    return item.module


def _item_payload(spec: PluginSpec, item: PluginItem, mode: str, field: str) -> Any:
    """The payload ``item`` contributes to ``field`` under ``mode``.

    ``None`` for an mcp-server item that serves its connector, which contributes no ``mcp`` entry of its own.
    """
    if mode == "mcp_entry":
        return _mcp_entry_payload(item)
    if mode == "skill_entry":
        return _skill_entry_payload(spec, item)
    if mode == "config_row":
        return _config_row_payload(item, field)
    return _string_item_value(item, mode)


def _installed_connector_payload(spec: PluginSpec, item: PluginItem) -> dict[str, Any]:
    """The installed-connector entry of the connector ``item`` ships, its display the item's and the plugin's.

    The connector's cardinality is the one the item's kind gives, whatever the item declares.
    """
    if item.connector is None:
        raise AssertionError
    icon = spec.icon if spec.icon is not None and spec.icon.startswith("https://") else None
    entry = InstalledConnector(
        item=item.name,
        plugin=spec.name,
        display_name=connector_display_name(spec, item),
        description=item.description,
        icon_url=icon,
        connector=item.connector.model_copy(update={"cardinality": connector_cardinality(item.kind)}),
    )
    return entry.model_dump(mode="json", exclude_none=True)


# The key a dict-shaped entry of each shape is matched on: a config row by its module, an mcp
# entry by its title, a skill entry by its name, an installed connector by its connector's id.
_PAYLOAD_KEY: dict[str, Callable[[dict[str, Any]], Any]] = {
    "config_row": lambda entry: entry.get("module"),
    "mcp_entry": lambda entry: entry.get("title"),
    "skill_entry": lambda entry: entry.get("name"),
    CONNECTOR_ENTRY: lambda entry: (entry.get("connector") or {}).get("id"),
}


def _merge_config_row(rows: list[dict[str, Any]], row: dict[str, Any]) -> None:
    """Merge ``row`` into the one row of its module in ``rows``, which names the connector any of its items declares.

    A row naming a connector other than the module's stays beside it, for :func:`collisions` to refuse.
    """
    connector = row.get("connector")
    same = [each for each in rows if each["module"] == row["module"]]
    if not same or (connector is not None and all(each.get("connector", connector) != connector for each in same)):
        rows.append(row)
    elif connector is not None:
        same[0].setdefault("connector", connector)


def _add_payload(grouped: dict[str, _FieldTargets], field: str, mode: str, payload: Any) -> None:
    """Add ``payload`` to ``field``'s targets under ``mode``, deduped by its key."""
    target = grouped.setdefault(field, _FieldTargets(mode=mode, values=[]))
    if mode == "config_row":
        _merge_config_row(target.values, payload)
    elif mode in _PAYLOAD_KEY:
        key = _PAYLOAD_KEY[mode]
        if not any(key(existing) == key(payload) for existing in target.values):
            target.values.append(payload)
    elif payload not in target.values:
        target.values.append(payload)


def _grouped_targets(spec: PluginSpec) -> dict[str, _FieldTargets]:
    """Group the spec's provides items by the manifest field they target.

    Every ``env_selected`` (``config``) item is skipped — it has no manifest field. Values are
    de-duplicated per field: multiple items sharing a module collapse to one entry, the same
    whatever their order; a dict entry is deduped by its identifying key. The connector an item
    ships adds its installed-connector entry. An item kind with no binding raises :class:`ManifestBindingError`.
    """
    grouped: dict[str, _FieldTargets] = {}
    for item in spec.provides:
        binding = KIND_MANIFEST_BINDINGS.get(item.kind)
        if binding is None:
            raise ManifestBindingError(f"no manifest binding for plugin item kind {item.kind.value!r}")
        if binding.mode != "env_selected":
            field = binding.field
            if field is None:  # pragma: no cover - guarded by the binding invariant
                raise ManifestBindingError(
                    f"binding for kind {item.kind.value!r} names no field but is not env-selected"
                )
            payload = _item_payload(spec, item, binding.mode, field)
            if payload is not None:
                _add_payload(grouped, field, binding.mode, payload)
        if item.connector is not None:
            _add_payload(grouped, "connectors", CONNECTOR_ENTRY, _installed_connector_payload(spec, item))
    return grouped


def _existing_list(manifest_dict: dict[str, Any], field: str) -> list[Any]:
    """The current value of a list-shaped manifest field, or ``[]`` when unset."""
    value = manifest_dict.get(field)
    return value if isinstance(value, list) else []


def _ensure_list(manifest_dict: dict[str, Any], field: str) -> list[Any]:
    """The list-shaped manifest field, replacing an absent or non-list value with a fresh list.

    The fresh list is stored in place so the caller appends into the live manifest.
    """
    entries = manifest_dict.get(field)
    if not isinstance(entries, list):
        entries = []
        manifest_dict[field] = entries
    return entries


# -- collision handlers, one per patch shape ---------------------------------


def _collide_config_row(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> list[str]:
    entries = _existing_list(manifest_dict, field)
    occupied = {entry.get("module") for entry in entries} | {entry.get("title") for entry in entries}
    connectors: dict[str, list[str]] = {}
    for row in target.values:
        connectors.setdefault(row["module"], []).append(repr(row.get("connector")))
    found = [f"{field} entry with module {module!r} already exists" for module in connectors if module in occupied]
    found.extend(
        f"{field} entry with module {module!r} names one connector "
        f"but this plugin's items of that module declare {', '.join(declared)}"
        for module, declared in connectors.items()
        if len(declared) > 1
    )
    return found


def _collide_string_list(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> list[str]:
    entries = _existing_list(manifest_dict, field)
    return [f"{field} already contains {value!r}" for value in target.values if value in entries]


def _collide_skill_entry(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> list[str]:
    present = {entry.get("name") for entry in _existing_list(manifest_dict, field)}
    return [f"{field} entry named {p['name']!r} already exists" for p in target.values if p["name"] in present]


def _collide_scalar_module(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> list[str]:
    current = manifest_dict.get(field)
    if current:
        return [f"{field} is already set to {current!r} (cannot install {module!r})" for module in target.values]
    if len(target.values) > 1:
        joined = ", ".join(repr(module) for module in target.values)
        return [f"{field} is a single-module slot but this plugin provides {joined}"]
    return []


_COLLIDE_HANDLERS: dict[str, Callable[[dict[str, Any], str, _FieldTargets], list[str]]] = {
    "config_row": _collide_config_row,
    "module_list": _collide_string_list,
    "package_list": _collide_string_list,
    "skill_entry": _collide_skill_entry,
    "scalar_module": _collide_scalar_module,
}


# -- names of the one list of tools' and connectors' names -------------------


def _connector_entry_names(entry: dict[str, Any]) -> list[str]:
    connector = entry.get("connector") or {}
    connector_id = connector.get("id")
    return [] if connector_id is None else connector_prefixes(connector_id, connector.get("sub_services") or {})


def _mcp_entry_names(entry: dict[str, Any]) -> list[str]:
    title = entry.get("title")
    return [as_served(title)] if isinstance(title, str) else []


# The names an entry of each shape takes in the list; an entry of any other shape takes none.
_ENTRY_NAMES: dict[str, Callable[[dict[str, Any]], list[str]]] = {
    CONNECTOR_ENTRY: _connector_entry_names,
    "mcp_entry": _mcp_entry_names,
}


def _target_names(target: _FieldTargets) -> list[str]:
    names = _ENTRY_NAMES.get(target.mode)
    return [] if names is None else [name for payload in target.values for name in names(payload)]


def _document_holders(manifest_dict: dict[str, Any]) -> dict[str, str]:
    """The holder of each name the document's own ``connectors`` and ``mcp`` entries take."""
    holders: dict[str, str] = {}
    for entry in _existing_list(manifest_dict, "connectors"):
        for name in _connector_entry_names(entry):
            holders[name] = f"connector {entry['connector']['id']}"
    for entry in _existing_list(manifest_dict, "mcp"):
        for name in _mcp_entry_names(entry):
            holders.setdefault(name, f"the manifest entry {entry['title']}")
    return holders


def brought_names(spec: PluginSpec, installed: PluginSpec | None = None) -> list[str]:
    """The names ``spec`` takes in the list of tools' and connectors' names.

    Its connectors' ids, their servers' titles and its ``mcp`` titles, each as it is served, less
    those of the ``installed`` version it replaces.
    """
    own = set() if installed is None else set(brought_names(installed))
    names = [name for target in _grouped_targets(spec).values() for name in _target_names(target)]
    return [name for name in names if name not in own]


# -- apply handlers, one per patch shape -------------------------------------


def _apply_keyed_entries(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> None:
    # The collisions() re-check in ``apply_provides`` rejects a key already present, so a
    # hand-written or previously-installed entry is never overwritten.
    entries = _ensure_list(manifest_dict, field)
    entries.extend(target.values)


def _apply_string_list(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> None:
    entries = _ensure_list(manifest_dict, field)
    for value in target.values:
        if value in entries:
            continue
        # ``routers_modules`` is ordering-aware: a router listed AFTER the Studio SPA
        # catch-all serves nothing (the catch-all matches every path), so insert each
        # new router BEFORE the sentinel when present, preserving the relative order of
        # multiple inserted routers. Every other list field (and routers_modules without
        # the sentinel, where the loader owns catch-all placement) plain-appends.
        if field == "routers_modules" and STUDIO_SPA_ROUTER in entries:
            entries.insert(entries.index(STUDIO_SPA_ROUTER), value)
        else:
            entries.append(value)


def _apply_scalar_module(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> None:
    # The collisions() re-check rejects a spec with two distinct modules for one scalar
    # slot, so target.values holds at most one here.
    for module in target.values:
        manifest_dict[field] = module


_APPLY_HANDLERS: dict[str, Callable[[dict[str, Any], str, _FieldTargets], None]] = {
    "config_row": _apply_keyed_entries,
    "module_list": _apply_string_list,
    "package_list": _apply_string_list,
    "mcp_entry": _apply_keyed_entries,
    "skill_entry": _apply_keyed_entries,
    CONNECTOR_ENTRY: _apply_keyed_entries,
    "scalar_module": _apply_scalar_module,
}


# -- removal handlers, one per patch shape -----------------------------------


def _remove_by_predicate(manifest_dict: dict[str, Any], field: str, keep: Callable[[Any], bool]) -> bool:
    """Drop every list entry ``keep`` rejects; report whether the field changed."""
    entries = _existing_list(manifest_dict, field)
    kept = [entry for entry in entries if keep(entry)]
    if len(kept) != len(entries):
        manifest_dict[field] = kept
        return True
    return False


def _entry_key(mode: str, entry: Any) -> Any:
    """The key ``entry`` of a ``mode``-shaped list field is matched on; a plain string entry is its own key."""
    key = _PAYLOAD_KEY.get(mode)
    return entry if key is None else key(entry)


def _target_keys(target: _FieldTargets) -> set[Any]:
    """The entry keys ``target``'s references carry."""
    return {_entry_key(target.mode, payload) for payload in target.values}


def _remove_list_entries(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> bool:
    keys = _target_keys(target)
    return _remove_by_predicate(manifest_dict, field, lambda entry: _entry_key(target.mode, entry) not in keys)


def _remove_scalar_module(manifest_dict: dict[str, Any], field: str, target: _FieldTargets) -> bool:
    current = manifest_dict.get(field)
    if current is not None and current in target.values:
        manifest_dict[field] = None
        return True
    return False


_REMOVE_HANDLERS: dict[str, Callable[[dict[str, Any], str, _FieldTargets], bool]] = {
    "config_row": _remove_list_entries,
    "module_list": _remove_list_entries,
    "package_list": _remove_list_entries,
    "mcp_entry": _remove_list_entries,
    "skill_entry": _remove_list_entries,
    CONNECTOR_ENTRY: _remove_list_entries,
    "scalar_module": _remove_scalar_module,
}


@dataclass(frozen=True)
class _Displaced:
    """One list entry a patch took out, with the place it held.

    ``index`` is its position before the patch. ``after`` holds the key of the entry
    right before it and ``before`` the key of the first following entry the patch kept,
    each as a one-element tuple, or ``()`` when there is none.
    """

    index: int
    entry: Any
    after: tuple[Any] | tuple[()]
    before: tuple[Any] | tuple[()]


@dataclass(frozen=True)
class ProvidesUndo:
    """What one install or update patch changed, so :func:`revert_provides` reverses exactly that.

    ``applied`` is the spec whose references the patch added. ``removed`` maps each list field
    the patch took entries out of to its patch shape and those entries, in list order, each as
    stored and with the place it held. ``scalars`` maps each single-module slot the patch touched to whether it was set
    and its value before the patch. ``created`` names the list fields the patch created.
    """

    applied: PluginSpec
    removed: dict[str, tuple[str, list[_Displaced]]]
    scalars: dict[str, tuple[bool, Any]]
    created: frozenset[str]


def _undo_of(manifest_dict: dict[str, Any], applied: PluginSpec, displaced: PluginSpec | None) -> ProvidesUndo:
    """The :class:`ProvidesUndo` of a patch that applies ``applied`` after removing ``displaced``.

    Read from ``manifest_dict`` BEFORE the patch mutates it.
    """
    applied_targets = _grouped_targets(applied)
    displaced_targets = _grouped_targets(displaced) if displaced is not None else {}
    removed: dict[str, tuple[str, list[_Displaced]]] = {}
    for field, target in displaced_targets.items():
        if target.mode == "scalar_module":
            continue
        keys = _target_keys(target)
        listed = [_entry_key(target.mode, entry) for entry in _existing_list(manifest_dict, field)]
        entries = [
            _Displaced(
                index=index,
                entry=copy.deepcopy(entry),
                after=(listed[index - 1],) if index > 0 else (),
                before=next(((key,) for key in listed[index + 1 :] if key not in keys), ()),
            )
            for index, entry in enumerate(_existing_list(manifest_dict, field))
            if listed[index] in keys
        ]
        if entries:
            removed[field] = (target.mode, entries)
    scalars = {
        field: (field in manifest_dict, manifest_dict.get(field))
        for targets in (displaced_targets, applied_targets)
        for field, target in targets.items()
        if target.mode == "scalar_module"
    }
    created = frozenset(
        field
        for field, target in applied_targets.items()
        if target.mode != "scalar_module" and field not in manifest_dict
    )
    return ProvidesUndo(applied=applied, removed=removed, scalars=scalars, created=created)


_NO_HOLDERS: Mapping[str, str] = MappingProxyType({})


def collisions(manifest_dict: dict[str, Any], spec: PluginSpec, holders: Mapping[str, str] = _NO_HOLDERS) -> list[str]:
    """Human-readable descriptions of every provides item that cannot be applied cleanly against ``manifest_dict``.

    An empty list means the spec is safe to apply. ``holders`` gives the holder of each of
    :func:`brought_names` that is taken in the list of tools' and connectors' names.

    A ``config_row`` item collides when an existing entry already carries that
    module or that title, or when another item of its module declares another connector;
    a ``module_list``/``package_list`` item when the exact string is already present;
    a ``scalar_module`` item when the slot is already truthy, OR when the spec itself provides
    two distinct modules for one single-module slot (an intra-spec self-conflict a
    last-write-wins apply would otherwise silently drop). An ``mcp_entry`` item and a shipped connector collide when a
    name they take is in ``holders`` or is taken by an ``mcp`` or ``connectors`` entry of the
    manifest. A ``skill_entry`` item collides when an existing
    manifest ``skills`` entry already carries its name (hand-written or previously
    installed) — never overwritten. ``env_selected``
    (``config``) items never collide.
    """
    taken = {**_document_holders(manifest_dict), **holders}
    messages: list[str] = []
    for field, target in _grouped_targets(spec).items():
        if target.mode in _ENTRY_NAMES:
            names = _target_names(target)
            messages.extend(name_taken_refusal(name, taken[name]) for name in names if name in taken)
        else:
            messages.extend(_COLLIDE_HANDLERS[target.mode](manifest_dict, field, target))
    return messages


def apply_provides(
    manifest_dict: dict[str, Any], spec: PluginSpec, holders: Mapping[str, str] = _NO_HOLDERS
) -> ProvidesUndo:
    """Patch ``manifest_dict`` in place, adding one manifest reference per provides target.

    Re-checks :func:`collisions` over ``holders`` first — the install pre-flight may have raced a
    foreign manifest edit — and raises :class:`ManifestCollisionError` listing
    every collision before mutating anything. ``env_selected`` (``config``) items
    add nothing. Returns the :class:`ProvidesUndo` that reverses this patch.
    """
    found = collisions(manifest_dict, spec, holders)
    if found:
        raise ManifestCollisionError("; ".join(found))
    undo = _undo_of(manifest_dict, spec, None)
    for field, target in _grouped_targets(spec).items():
        _APPLY_HANDLERS[target.mode](manifest_dict, field, target)
    return undo


# The keys the operator sets on an installed entry, per manifest field; an update keeps them.
_OPERATOR_KEYS = {
    "tools": ("include", "exclude", "extensions"),
    "agents": ("include", "exclude"),
    "mcp": ("include", "exclude", *MCPServerOwnSettings.model_fields),
}


def update_provides(
    manifest_dict: dict[str, Any],
    old_spec: PluginSpec,
    new_spec: PluginSpec,
    holders: Mapping[str, str] = _NO_HOLDERS,
) -> ProvidesUndo:
    """Swap ``old_spec``'s manifest references for ``new_spec``'s in place, keeping what the operator set on them.

    :func:`remove_provides` of ``old_spec`` then :func:`apply_provides` of ``new_spec`` over
    ``holders``, with one addition: the operator's keys an entry of ``old_spec`` carries in the
    manifest before the swap are set on the entry ``new_spec`` appends under the same key.
    Every other key of that entry is ``new_spec``'s payload. Returns the :class:`ProvidesUndo`
    that reverses this swap.
    """
    undo = _undo_of(manifest_dict, new_spec, old_spec)
    kept: dict[str, dict[Any, dict[str, Any]]] = {}
    for field, target in _grouped_targets(old_spec).items():
        if field in _OPERATOR_KEYS:
            replaced = _target_keys(target)
            kept[field] = {
                key: {name: entry[name] for name in _OPERATOR_KEYS[field] if name in entry}
                for entry in _existing_list(manifest_dict, field)
                if (key := _entry_key(target.mode, entry)) in replaced
            }
    remove_provides(manifest_dict, old_spec)
    apply_provides(manifest_dict, new_spec, holders)
    for field, target in _grouped_targets(new_spec).items():
        if field in kept:
            appended = _target_keys(target)
            for entry in _existing_list(manifest_dict, field):
                key = _entry_key(target.mode, entry)
                if key in appended:
                    entry.update(kept[field].get(key, {}))
    return undo


def revert_provides(manifest_dict: dict[str, Any], undo: ProvidesUndo) -> None:
    """Reverse in place the install or update patch ``undo`` was returned by.

    Every manifest edit made since the patch stands: the applied spec's references are
    removed (:func:`remove_provides`), each entry the patch took out goes back as stored,
    next to the neighbour it had when that one is still listed (a router never after the
    Studio SPA catch-all), each single-module slot the patch touched gets its prior value
    back, and a list field the patch created is dropped when it is left empty. An entry or slot value
    to put back that another edit has already put in place raises
    :class:`ManifestCollisionError` naming each, and the caller's write persists nothing.
    """
    remove_provides(manifest_dict, undo.applied)
    found = _revert_conflicts(manifest_dict, undo)
    if found:
        raise ManifestCollisionError("; ".join(found))
    _restore_displaced(manifest_dict, undo)
    for field in undo.created:
        if manifest_dict.get(field) == []:
            del manifest_dict[field]


def _revert_conflicts(manifest_dict: dict[str, Any], undo: ProvidesUndo) -> list[str]:
    """Name each entry or slot value ``undo`` would put back that another edit already holds."""
    found: list[str] = []
    for field, (mode, entries) in undo.removed.items():
        present = {_entry_key(mode, entry) for entry in _existing_list(manifest_dict, field)}
        found.extend(
            f"{field} entry {_entry_key(mode, displaced.entry)!r} is already back in the manifest"
            for displaced in entries
            if _entry_key(mode, displaced.entry) in present
        )
    for field, (_was_set, value) in undo.scalars.items():
        current = manifest_dict.get(field)
        if value and current is not None and current != value:
            found.append(f"{field} is now set to {current!r} (cannot restore {value!r})")
    return found


def _key_position(entries: list[Any], mode: str, key: Any) -> int | None:
    """The index of the first entry of ``entries`` matched by ``key``, or ``None``."""
    return next((index for index, entry in enumerate(entries) if _entry_key(mode, entry) == key), None)


def _restore_position(entries: list[Any], field: str, mode: str, displaced: _Displaced) -> int:
    """Where ``displaced`` goes back into the current ``entries`` of ``field``.

    Right after the entry that preceded it, when that entry is still listed; else right
    before the first following entry the patch kept, when that one is still listed; else
    its old index, capped at the list's end. In ``routers_modules`` the place is moved up
    to just before the Studio SPA catch-all when it would land after it, the same rule
    the apply follows.
    """
    position: int | None = None
    if displaced.after:
        found = _key_position(entries, mode, displaced.after[0])
        position = None if found is None else found + 1
    if position is None and displaced.before:
        position = _key_position(entries, mode, displaced.before[0])
    if position is None:
        position = min(displaced.index, len(entries))
    if field == "routers_modules" and STUDIO_SPA_ROUTER in entries:
        position = min(position, entries.index(STUDIO_SPA_ROUTER))
    return position


def _restore_displaced(manifest_dict: dict[str, Any], undo: ProvidesUndo) -> None:
    """Put back each list entry and empty single-module slot the patch ``undo`` displaced."""
    for field, (mode, entries) in undo.removed.items():
        restored = _ensure_list(manifest_dict, field)
        for displaced in entries:
            restored.insert(_restore_position(restored, field, mode, displaced), copy.deepcopy(displaced.entry))
    for field, (was_set, value) in undo.scalars.items():
        if manifest_dict.get(field) is not None:
            continue
        if was_set:
            manifest_dict[field] = value
        else:
            manifest_dict.pop(field, None)


def remove_provides(manifest_dict: dict[str, Any], spec: PluginSpec) -> bool:
    """Remove every manifest reference the spec's provides created; return whether anything changed.

    Convergent — an already-removed entry is skipped, so a re-run after a partial
    uninstall completes the removal. ``config_row`` entries are dropped by
    matching ``module`` regardless of title, because once the plugin leaves its environment the
    import fails and a leftover entry bricks the next boot; any operator
    include/exclude/extensions customization on such an entry is removed with it
    (inherent to uninstalling the plugin). A ``scalar_module`` slot is cleared to
    ``None`` only while it still equals the spec's module — a foreign value means
    the operator replaced it, so it is left untouched. An ``mcp_entry`` item drops
    the manifest ``mcp`` entry matching its title; a title already gone is skipped
    (convergent), never an error. A ``skill_entry`` item drops the manifest ``skills``
    entry matching its name, whatever version or description it holds; a name already gone
    is skipped (convergent). A shipped connector drops the manifest
    ``connectors`` entry matching its ``id``; an entry already gone is skipped (convergent), never an
    error. ``env_selected`` (``config``) items remove nothing.
    """
    changed = False
    for field, target in _grouped_targets(spec).items():
        if _REMOVE_HANDLERS[target.mode](manifest_dict, field, target):
            changed = True
    return changed
