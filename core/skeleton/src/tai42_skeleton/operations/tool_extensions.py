"""Tool-extension operations — read and author a tool's applied extension combos.

The ``extensions`` MAP on a ``tools``/``mcp`` config, or in the settings of a connector's
mounted server, is the single source of truth for which clip-on powers
(chain/batch/monitor/…) a tool carries, decoupled from ``include``/``exclude``
(selection). These operations read and write that map through the single
:class:`~tai42_skeleton.config.service.service.ConfigService` pipeline: the mutator upserts the
providing config's ``extensions`` entry on the PRESERVED document, then ConfigService
validates, builds, persists, and broadcasts the reload — so the map, the bound
branch tools, and the whole-fleet surface stay in sync automatically (every worker
re-reads the persisted manifest and rebinds). A mounted server's settings are stored
apart from the manifest: their write is judged the same, and re-mounts the connector's
servers on every worker.

The concrete app singleton (``from tai42_skeleton.app import instance``) is reached
for the live manifest's resolved selection maps, the MCP-bound-tool map, and the
extension registry — none of which ride the emitted ``live_manifest`` dict.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field
from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.manifest import ExtensionElement, ExtensionsConfigMixin
from tai42_contract.ownership import OwnershipAct
from tai42_contract.responses import ApplyResponse

from tai42_skeleton.app import instance
from tai42_skeleton.app.boot_rules import translate_config_invariants
from tai42_skeleton.config.marker_resolution import resolved_document
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.connectors.custom.reach import permitted_connectors
from tai42_skeleton.connectors.managed_listing import MountedServer
from tai42_skeleton.connectors.providers.registry import CustomSource
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest, union_tool_extensions
from tai42_skeleton.operations._broadcast import apply_response
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.manifest.mounted_settings import write_mounted_server_settings
from tai42_skeleton.operations.manifest.reads import (
    normalized_extension_map,
    read_preserved_document,
    titles_out_of_reach,
)
from tai42_skeleton.operations.response_models.tool_extensions import ToolExtensionCombosModified, ToolExtensionsView

type Owner = tuple[Literal["tools", "mcp", "connector"], str]
"""The config that provides a tool: a manifest section and its key there, a module or an MCP title, or
``connector`` and the title of a connector's mounted server."""

type Combos = list[list[ExtensionElement]]


class ToolExtensionsUpdate(BaseModel):
    """Set a tool's applied extension combos — the full list of combos, authored losslessly.

    Each combo element is an extension name or a ``{"name", "config"}`` mapping
    binding author config. An empty list clears them.
    """

    combos: list[list[ExtensionElement]]


class ToolExtensionCombosModify(BaseModel):
    """Add and/or remove single extension combos on a tool, granular over the full ``set`` write.

    Each combo is authored losslessly, exactly as ``combos`` above.
    """

    add: list[list[ExtensionElement]] = Field(default_factory=list)
    remove: list[list[ExtensionElement]] = Field(default_factory=list)


def _live_manifest() -> Manifest:
    return instance.app.admin.live_manifest_typed


def _owning_configs(manifest: Manifest, name: str) -> list[Owner]:
    """Every config that PROVIDES ``name``, as ``(kind, key)`` pairs.

    ``key`` is the module for a ``tools`` config, the title for an ``mcp`` config and for a
    ``connector``'s mounted server.
    A local tool is owned when its resolved selection recorded it under the
    config's module; an mcp tool when resolved selection OR the live
    mcp-bound-tool map recorded it under the config's title; a mounted server's when it is
    bound, or was skipped at the bind, which a branch its extensions make can cause.

    A branch/composed tool (the tool an extension combo PRODUCES, e.g.
    ``weather_chain``) is never itself an extension TARGET — only its base tool is —
    so it reports no owner. The mcp-bound-tool map records branch names alongside
    bases, so without this guard an mcp branch tool would resolve a bogus owner and
    corrupt the manifest on write; excluding it makes a branch tool report no owner
    exactly as the base-only ``resolved_includes`` path already does for local
    tools.
    """
    if instance.app.tools.is_branch(name):
        return []
    owners: list[Owner] = []
    owners.extend(
        ("tools", cfg.module)
        for cfg in manifest.tools
        if name in manifest.resolved_includes.get(("tools", cfg.module), set())
    )
    owners.extend(
        ("mcp", cfg.title)
        for cfg in manifest.mcp
        if name in manifest.resolved_includes.get(("mcp", cfg.title), set())
        or name in instance.app.tools.mcp_bound_names(cfg.title)
    )
    owners.extend(
        ("connector", title)
        for title in instance.app._mounted_servers
        if name in instance.app.tools.mcp_bound_names(title) or name in instance.app._mcp_skipped_tools.get(title, {})
    )
    return owners


def _other_mappers(manifest: Manifest, name: str, owner: Owner) -> list[str]:
    """The configs OTHER than the providing one whose ``extensions`` map also carries ``name``.

    A write would leave their combos behind and the union GET would disagree with
    what was authored, so any such config is a 409.
    """
    kind, key = owner
    others: list[str] = []
    others.extend(
        f"tools:{cfg.module}"
        for cfg in manifest.tools
        if name in cfg.extensions and not (kind == "tools" and cfg.module == key)
    )
    others.extend(
        f"mcp:{cfg.title}"
        for cfg in manifest.mcp
        if name in cfg.extensions and not (kind == "mcp" and cfg.title == key)
    )
    if name in manifest.api_tools.extensions:
        others.append("api_tools")
    return others


def _resolve_single_owner(manifest: Manifest, name: str) -> Owner:
    """The ONE config that provides ``name`` as ``(kind, key)``, or a loud reject.

    No owner → 400, multiple owners → 400, a mapping split across configs → the
    409 consolidation error. Shared by every door that writes a tool's
    ``extensions`` entry so the resolution stays byte-identical.
    """
    owners = _owning_configs(manifest, name)
    if not owners:
        raise BadRequestError(f"tool {name!r} is not currently provided by any config")
    if len(owners) > 1:
        where = ", ".join(f"{kind}:{key}" for kind, key in owners)
        raise BadRequestError(
            f"tool {name!r} is provided by multiple configs ({where}); cannot determine which to edit"
        )
    owner = owners[0]
    conflicting = _other_mappers(manifest, name, owner)
    if conflicting:
        raise ConflictError(
            f"tool {name!r} extensions are also mapped by other config(s) ({', '.join(conflicting)}); "
            "consolidate the mapping into the providing config first"
        )
    return owner


async def _refuse_unregistered(name: str) -> None:
    """Raise ``NotFoundError`` where no tool ``name`` is registered, or its connector is out of the caller's reach."""
    registered = await instance.app.tools.has_tool(name)
    if not registered or any(
        name in instance.app.tools.mcp_bound_names(title) for title in await titles_out_of_reach()
    ):
        raise NotFoundError(f"tool {name!r} is not a registered tool")


async def _owning_mounted_server(owner: Owner) -> MountedServer | None:
    """The mounted server ``owner`` names, ``None`` for a manifest config.

    A custom connector's is written by its maker alone: anyone else is refused as out of the connector's reach.
    """
    kind, title = owner
    if kind != "connector":
        return None
    server = instance.app._mounted_servers[title]
    connector_id = server.ref.connector_id
    if isinstance(server.connector.source, CustomSource) and connector_id not in await permitted_connectors(
        acting_principal(), OwnershipAct.EDIT
    ):
        raise NotFoundError(str(ConnectorOutOfReachError(connector_id)))
    return server


def _mounted_combos(server: MountedServer, name: str) -> Combos:
    """The combos ``server``'s settings attach to its tool served as ``name``, ``!ENV`` markers intact."""
    stored = server.settings.extensions
    return next((stored[own] for own in reversed(stored) if server.served_name(own) == name), [])


async def _write_mounted_combos(server: MountedServer, name: str, edit: Callable[[Combos], Combos]) -> dict[str, Any]:
    """Store what ``edit`` makes of the combos ``server``'s settings attach to ``name``; an empty list drops the tool.

    ``edit`` receives them as they are stored now.
    """

    def edited(held: MountedServer) -> MountedServerSettings:
        combos = edit(_mounted_combos(held, name))
        # Several of the server's own names can be served as ``name``.
        extensions = {own: kept for own, kept in held.settings.extensions.items() if held.served_name(own) != name}
        if combos:
            extensions[held.own_name(name)] = combos
        return held.settings.model_copy(update={"extensions": extensions})

    try:
        return await write_mounted_server_settings(server, edited)
    except LookupError as exc:
        raise BadRequestError(f"the connector's server that provides tool {name!r} is no longer mounted") from exc


def _stored_tool_combos(document: dict[str, Any], name: str) -> list[list[ExtensionElement]]:
    """Every combo the stored manifest ``document`` attaches to ``name``, ``!ENV`` markers intact.

    The preserved ``tools``, ``mcp`` and ``api_tools`` maps are normalized to the stored shape
    and unioned in the manifest's own order, so the answer lists what is written, never a
    resolved value.
    """
    entry_maps = [
        normalized_extension_map(entry["extensions"])
        for section in ("tools", "mcp")
        for entry in document.get(section, [])
        if entry.get("extensions")
    ]
    api_tools_map = normalized_extension_map(document.get("api_tools", {}).get("extensions") or {})
    return union_tool_extensions(entry_maps, api_tools_map).get(name, [])


def _stored_owner_entry(document: dict[str, Any], owner: Owner, name: str) -> dict[str, Any]:
    """The entry of the stored ``document`` that ``owner`` names, the one a write to tool ``name`` edits.

    ``owner`` carries the key the process runs on, so a stored key that is an ``!ENV`` marker is
    compared by its value. An owner that left ``document`` (a concurrent edit) raises ``BadRequestError``.
    """
    section, key = owner
    key_field = "module" if section == "tools" else "title"
    entries = document.get(section, [])
    stored_keys = {section: [entry.get(key_field) for entry in entries]}
    keys = resolved_document(stored_keys, "the manifest")[section]
    for entry, entry_key in zip(entries, keys, strict=True):
        if entry_key == key:
            return entry
    raise BadRequestError(f"providing config for tool {name!r} not found in the manifest")


def _stored_entry_combos(entry: dict[str, Any], name: str) -> list[list[ExtensionElement]]:
    """The stored ``entry``'s own combos for ``name``, ``!ENV`` markers intact.

    After ``_resolve_single_owner``'s gates the providing entry's are the union view, and they are
    what the granular merge edits.
    """
    return normalized_extension_map(entry.get("extensions") or {}).get(name, [])


def _normalized_combos(name: str, combos: list[list[ExtensionElement]]) -> list[list[ExtensionElement]]:
    """A caller's combos for tool ``name``, read by the contract's combo rules into their stored form.

    Every door reads them here, so a combo the rules refuse is one ``BadRequestError`` text on each,
    and add/remove membership compares against the PERSISTED shape.
    """
    if not combos:
        return []
    return validate_body(
        ExtensionsConfigMixin, {"extensions": {name: combos}}, f"extensions for tool {name!r}"
    ).extensions[name]


def _validate_combos_against_registry(combos: list[list[ExtensionElement]]) -> None:
    """Reject an unknown extension name and a double-non-stackable-kind combo against the LIVE registry.

    Runs before any persist — one bad combo fails the whole write. Delegates to
    the ``app.extensions.validate_combo`` accessor (the shared combo-validation
    seam) so the manifest can never carry an illegal combo.
    """
    for combo in combos:
        try:
            instance.app.extensions.validate_combo(combo)
        except TaiValidationError as exc:
            raise BadRequestError(str(exc)) from exc


def _apply_combos(entry: dict[str, Any], name: str, combos: list[list[ExtensionElement]]) -> None:
    """Upsert ``extensions[name]`` in the providing config's stored ``entry``.

    ``include``/``exclude`` are untouched. An empty ``combos`` drops the tool's
    key (and the whole ``extensions`` map if it empties), never writing a
    present-but-empty value.
    """
    extensions = dict(entry.get("extensions") or {})
    if combos:
        extensions[name] = combos
    else:
        extensions.pop(name, None)
    if extensions:
        entry["extensions"] = extensions
    else:
        entry.pop("extensions", None)


@operation(
    summary="Get a tool's applied extension combos",
    tags=["extensions"],
    errors=[NotFoundError],
    response_model=ToolExtensionsView,
)
async def get_tool_extensions(name: str) -> dict:
    """Return the tool's applied extension combos and the available extensions; 404 for an unknown tool.

    The combos are served as stored, ``!ENV`` markers intact; no resolved value leaves on the wire.
    """
    await _refuse_unregistered(name)
    bound = instance.app.tools.mcp_bound_names
    server = next((held for title, held in instance.app._mounted_servers.items() if name in bound(title)), None)
    combos = _stored_tool_combos(read_preserved_document(), name) if server is None else _mounted_combos(server, name)
    return {"combos": combos, "available": instance.app.extensions.available_extensions()}


@operation(
    summary="Set a tool's applied extension combos",
    tags=["extensions"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, NotFoundError],
    request_model=ToolExtensionsUpdate,
    response_model=ApplyResponse,
)
async def set_tool_extensions(name: str, combos: list[list[ExtensionElement]]) -> object:
    """Author all of a tool's extension combos through the pipeline (build, persist, broadcast).

    Owner resolution, the consolidation-conflict check, the contract's combo rules and the
    registry combo validation all run BEFORE the pipeline (nothing persisted on a reject). The
    mutator then upserts the providing config's ``extensions`` entry, and
    ConfigService validates the whole document, builds it, persists, and
    broadcasts the reload so every worker rebinds; the per-worker fleet report rides
    the response as its ``fanout`` summary. The build and the persist have already
    landed, so re-running the apply (or a ``reload_config``) is the recovery for a
    sibling that did not converge. A tool of a connector's mounted server has its combos
    written to the server's settings, judged the same, and the connector's servers re-mounted;
    a custom connector's are its maker's to write, anyone else's write a 404.
    """
    owner = _resolve_single_owner(_live_manifest(), name)
    server = await _owning_mounted_server(owner)

    combos = _normalized_combos(name, combos)
    _validate_combos_against_registry(combos)

    def mutator(document: dict[str, Any]) -> None:
        _apply_combos(_stored_owner_entry(document, owner, name), name, combos)

    # ConfigService validates the whole document with the new map BEFORE persisting,
    # so a malformed entry rejects loudly (400) instead of corrupting the store.
    with translate_config_invariants(BadRequestError):
        try:
            if server is not None:
                return await _write_mounted_combos(server, name, lambda _held: combos)
            result = await ConfigService.from_app().apply_change(mutator)
        except ValueError as exc:
            raise BadRequestError(f"invalid extensions for tool {name!r}: {exc}") from exc
    return apply_response(result)


def _merge_combo_edits(current: list[Any], add_combos: list[Any], remove_combos: list[Any], name: str) -> list[Any]:
    """The merged combo list — ``current`` plus ``add_combos`` minus ``remove_combos``.

    With the two membership guards: an add already attached is a loud 400, a
    remove not attached a loud 404 (each naming the combo). Returns kept combos
    (removals dropped) then the additions, in order.
    """
    for combo in add_combos:
        if combo in current:
            raise BadRequestError(f"combo {json.dumps(combo)} is already attached to tool {name!r}")
    for combo in remove_combos:
        if combo not in current:
            raise NotFoundError(f"combo {json.dumps(combo)} is not attached to tool {name!r}")
    return [combo for combo in current if combo not in remove_combos] + add_combos


def _modified(combos: Combos, span_release_error: str | None) -> dict[str, Any]:
    """The answer of a combo edit that left the tool with ``combos``."""
    return {
        "combos": combos,
        "available": instance.app.extensions.available_extensions(),
        "span_release_error": span_release_error,
    }


@operation(
    summary="Add or remove single extension combos on a tool",
    tags=["extensions"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, NotFoundError],
    request_model=ToolExtensionCombosModify,
    response_model=ToolExtensionCombosModified,
)
async def modify_tool_extension_combos(
    name: str,
    add: list[list[ExtensionElement]] | None = None,
    remove: list[list[ExtensionElement]] | None = None,
) -> dict:
    """Granularly edit a tool's extension combos: append ``add`` and drop ``remove``.

    Applied over the merge of its current combos, then persisted through the same
    pipeline ``set_tool_extensions`` rides. Pinned order (each check loud, nothing
    persisted on a reject): the tool must be
    REGISTERED (404, as ``get_tool_extensions``); its owning config resolves
    (400/400/409, or 404 for a custom connector's to all but its maker, as
    ``set_tool_extensions``); membership over the OWNING config's combos in their stored
    form — adding a present combo → 400, removing an absent one → 404, each naming the
    combo; the MERGED list validates against the live
    registry (400) before any write. Returns the tool's full new combos and the catalog in the
    GET door's shape, served as stored, ``!ENV`` markers intact (no resolved value leaves on the
    wire), plus the write's ``span_release_error``: each release of the write that failed after
    the persist, named with its error, ``None`` when every one released.
    """
    add = add or []
    remove = remove or []
    if not add and not remove:
        raise BadRequestError("at least one of 'add' or 'remove' must carry a combo")

    await _refuse_unregistered(name)

    owner = _resolve_single_owner(_live_manifest(), name)
    server = await _owning_mounted_server(owner)

    add_combos = _normalized_combos(name, add)
    remove_combos = _normalized_combos(name, remove)

    def merge(current: Combos) -> Combos:
        merged = _merge_combo_edits(current, add_combos, remove_combos, name)
        _validate_combos_against_registry(merged)
        return merged

    def mutator(document: dict[str, Any]) -> None:
        # The membership guards and the merge read ``document``, the stored manifest the
        # write exclusion holds, so a concurrent edit is merged over, never overwritten.
        entry = _stored_owner_entry(document, owner, name)
        _apply_combos(entry, name, merge(_stored_entry_combos(entry, name)))

    with translate_config_invariants(BadRequestError):
        try:
            if server is not None:
                applied = await _write_mounted_combos(server, name, merge)
                # The re-mount read the settings back as the seal stored them.
                stored = _mounted_combos(instance.app._mounted_servers[server.title], name)
                return _modified(stored, applied["span_release_error"])
            result = await ConfigService.from_app().apply_change(mutator)
        except ValueError as exc:
            raise BadRequestError(f"invalid extensions for tool {name!r}: {exc}") from exc

    # The answer is the persisted document: the seal may retag a resolved value the mutator wrote.
    if result.document is None:
        raise AssertionError
    return _modified(_stored_tool_combos(result.document, name), result.span_release_error)
