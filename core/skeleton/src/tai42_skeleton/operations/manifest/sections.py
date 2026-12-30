"""Per-entry manifest-section add/remove doors (mcp / tools / agents) + set_mcp_config.

One add-mutator and one remove-mutator, parameterized on the section key, back the
six thin section ops — the sections share title-keyed identity and the same collision /
membership contract. Deep per-entry validation stays with the pipeline
(``_validate_manifest``), exactly as ``set_mcp_config``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_contract.app.responses import ApplyResponse
from tai42_contract.errors import UnavailableError

from tai42_skeleton.app.boot_rules import translate_config_invariants
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.connectors.managed_listing import MountedServer
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError, UpstreamError, operation
from tai42_skeleton.operations._broadcast import apply_response
from tai42_skeleton.operations.adapter import validate_body

from .models import (
    AgentsEntriesAdd,
    McpConfigUpdate,
    McpEntriesAdd,
    McpServerSettingsUpdate,
    McpToolFilterUpdate,
    ToolsEntriesAdd,
)
from .mounted_settings import installed_mounted_server, write_mounted_server_settings
from .reads import mounted_server_in_reach


@operation(
    summary="Replace the MCP config section and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, UnavailableError, UpstreamError],
    request_model=McpConfigUpdate,
    response_model=ApplyResponse,
)
async def set_mcp_config(mcp: list[Any]) -> dict:
    """Replace the manifest's ``mcp`` section through the pipeline and hot-reload the fleet.

    The mutator edits the PRESERVED document in place, then ConfigService validates, persists,
    reloads locally, and broadcasts the reload to the whole fleet. A malformed entry fails
    validation inside the transaction (nothing persisted) and maps to a loud 400.
    """

    def mutator(document: dict[str, Any]) -> None:
        document["mcp"] = mcp

    with translate_config_invariants(BadRequestError):
        try:
            result = await ConfigService.from_app().apply_change(mutator)
        except ValueError as exc:
            raise BadRequestError(f"invalid mcp config: {exc}") from exc
        return apply_response(result)


async def _write_mcp_server(
    title: str,
    server: MountedServer | None,
    of_mounted: Callable[[MountedServer], MountedServerSettings],
    of_entry: Callable[[dict[str, Any]], None],
) -> dict:
    """Store what ``of_mounted`` makes of ``server``'s settings; for ``None``, edit the ``mcp`` entry ``title``.

    ``of_entry`` edits the preserved document's entry in place. A title with neither is a 404.
    """

    def mutator(document: dict[str, Any]) -> None:
        for entry in document.get("mcp") or []:
            if isinstance(entry, dict) and entry.get("title") == title:
                of_entry(entry)
                return
        raise LookupError(title)

    with translate_config_invariants(BadRequestError):
        try:
            if server is not None:
                return await write_mounted_server_settings(server, of_mounted)
            result = await ConfigService.from_app().apply_change(mutator)
        except LookupError as exc:
            raise NotFoundError(f"unknown mcp entry title: {title!r}") from exc
        except ValueError as exc:
            raise BadRequestError(f"invalid mcp config: {exc}") from exc
        return apply_response(result)


@operation(
    summary="Set an MCP server's tool selection",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, NotFoundError, UnavailableError, UpstreamError],
    request_model=McpToolFilterUpdate,
    response_model=ApplyResponse,
)
async def set_mcp_tool_filter(title: str, include: list[str], exclude: list[str]) -> dict:
    """Set the ``include`` and ``exclude`` of the MCP server ``title``, by served tool names, on every worker.

    The server is the ``mcp`` entry of that title or an installed connector's mounted server; an entry's write
    hot-reloads the fleet, a mounted server's re-mounts its connector's servers.
    At most one of the two lists is non-empty; both together, an empty name or a repeated one is refused.
    Everything else of the server is kept as stored. An unknown title, a custom connector's
    mounted server among them, is a 404; unpicking a tool something still uses is a 409; for that check, a
    server whose start is in progress is a 503 with ``code`` ``mcp-server-starting``, one this worker has
    not loaded a 503 with ``code`` ``mcp-server-not-loaded``, and one this worker holds no listing for,
    whose last start or bind failed, a 502 with the recorded cause.
    """
    selection = validate_body(McpToolFilterUpdate, {"include": include, "exclude": exclude}, "tool selection")

    def select(entry: dict[str, Any]) -> None:
        entry["include"] = list(selection.include)
        entry["exclude"] = list(selection.exclude)

    def selected(held: MountedServer) -> MountedServerSettings:
        lists = {"include": selection.include, "exclude": selection.exclude}
        return held.settings.model_copy(
            update={field: [held.own_name(name) for name in names] for field, names in lists.items()}
        )

    return await _write_mcp_server(title, installed_mounted_server(title), selected, select)


@operation(
    summary="Set an MCP server's own timeouts and schema depth and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, NotFoundError],
    request_model=McpServerSettingsUpdate,
    response_model=ApplyResponse,
)
async def set_mcp_server_settings(
    title: str,
    call_timeout_seconds: float | None = None,
    probe_timeout_seconds: float | None = None,
    schema_max_depth: int | None = None,
) -> dict:
    """Set the own timeouts and schema depth of the MCP server ``title``, on every worker.

    The server is the ``mcp`` entry of that title or a connector's mounted server; an entry's write
    hot-reloads the fleet, a mounted server's re-mounts its connector's servers.
    The three are written together: one left out, or ``None``, is unset, and the installation's value applies.
    Everything else of the server is kept as stored. An unknown title, or a mounted server of a connector
    out of the caller's reach, is a 404.
    """
    given = {
        "call_timeout_seconds": call_timeout_seconds,
        "probe_timeout_seconds": probe_timeout_seconds,
        "schema_max_depth": schema_max_depth,
    }
    own = validate_body(McpServerSettingsUpdate, given, "server settings").model_dump()

    def set_own(entry: dict[str, Any]) -> None:
        for field, value in own.items():
            if value is None:
                entry.pop(field, None)
            else:
                entry[field] = value

    def with_own(held: MountedServer) -> MountedServerSettings:
        return held.settings.model_copy(update=own)

    return await _write_mcp_server(title, await mounted_server_in_reach(title), with_own, set_own)


def _merged_entries(current: list[Any], entries: list[Any], replace: bool) -> list[Any]:
    """The new section list from ``current`` + incoming ``entries``.

    Every entry must be a dict carrying a non-empty ``title`` string (else a ``ValueError`` naming
    the position); duplicate incoming titles are refused. A title already present is refused unless
    ``replace`` swaps the entry in at its current index; non-colliding entries append in given
    order. Pure / re-runnable: builds a fresh list from the arguments.
    """
    incoming_titles: list[str] = []
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"entry at position {position} must be a mapping carrying a 'title'")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
        title = entry.get("title")
        if not isinstance(title, str) or not title:
            raise ValueError(f"entry at position {position} must carry a non-empty 'title' string")
        incoming_titles.append(title)
    duplicates = sorted({t for t in incoming_titles if incoming_titles.count(t) > 1})
    if duplicates:
        raise ValueError(f"duplicate titles within entries: {duplicates}")

    current_titles = [e.get("title") if isinstance(e, dict) else None for e in current]
    by_title = dict(zip(incoming_titles, entries, strict=True))
    collisions = sorted(set(incoming_titles) & {t for t in current_titles if t is not None})
    if collisions and not replace:
        raise ValueError(f"entries already present (use replace): {collisions}")

    collided = set(collisions)
    kept = zip(current, current_titles, strict=True)
    result = [by_title[title] if title in collided else entry for entry, title in kept]
    result.extend(entry for title, entry in zip(incoming_titles, entries, strict=True) if title not in collided)
    return result


def _without_entry(current: list[Any], title: str) -> list[Any]:
    """``current`` minus the entry whose ``title`` matches.

    A missing title is a ``LookupError`` and a title more than one entry carries a ``ValueError``
    (either aborts the transaction). Pure / re-runnable.
    """
    result = [e for e in current if not (isinstance(e, dict) and e.get("title") == title)]
    carriers = len(current) - len(result)
    if not carriers:
        raise LookupError(title)
    if carriers > 1:
        raise ValueError(f"{carriers} entries carry the title {title!r}, so none is removed")
    return result


async def _apply_entries_add(section: str, entries: list[Any], replace: bool) -> dict:
    # Empty ``entries`` is refused INSIDE the try (op-level, so the projection path is
    # refused identically) — a guard above the try would escape as a 500.
    with translate_config_invariants(BadRequestError):
        try:
            if not entries:
                raise ValueError("entries must be a non-empty list")  # noqa: TRY301 in-try so the except maps it to a 400 identically on the projection path

            def mutator(document: dict[str, Any]) -> None:
                document[section] = _merged_entries(document.get(section) or [], entries, replace)

            result = await ConfigService.from_app().apply_change(mutator)
        except ValueError as exc:
            raise BadRequestError(f"invalid {section} config: {exc}") from exc
        return apply_response(result)


async def _apply_entry_remove(section: str, title: str) -> dict:
    with translate_config_invariants(BadRequestError):
        try:

            def mutator(document: dict[str, Any]) -> None:
                document[section] = _without_entry(document.get(section) or [], title)

            result = await ConfigService.from_app().apply_change(mutator)
        except LookupError as exc:
            raise NotFoundError(f"unknown {section} entry title: {title!r}") from exc
        except ValueError as exc:
            raise BadRequestError(f"invalid {section} config: {exc}") from exc
        return apply_response(result)


@operation(
    summary="Add or replace MCP config entries and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, ConflictError, UnavailableError, UpstreamError],
    request_model=McpEntriesAdd,
    response_model=ApplyResponse,
)
async def add_mcp_entries(entries: list[Any], replace: bool = False) -> dict:
    """Add ``entries`` to the manifest's ``mcp`` section (``replace`` swaps colliding titles) and reload."""
    return await _apply_entries_add("mcp", entries, replace)


@operation(
    summary="Remove one MCP config entry by title and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, NotFoundError],
    response_model=ApplyResponse,
)
async def remove_mcp_entry(title: str) -> dict:
    """Remove the ``mcp`` entry named ``title`` and hot-reload.

    An unknown title is a 404; a title more than one entry carries is a 400, and nothing is removed.
    """
    return await _apply_entry_remove("mcp", title)


@operation(
    summary="Add or replace tools config entries and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError],
    request_model=ToolsEntriesAdd,
    response_model=ApplyResponse,
)
async def add_tools_entries(entries: list[Any], replace: bool = False) -> dict:
    """Add ``entries`` to the manifest's ``tools`` section (``replace`` swaps colliding titles) and reload."""
    return await _apply_entries_add("tools", entries, replace)


@operation(
    summary="Remove one tools config entry by title and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, NotFoundError],
    response_model=ApplyResponse,
)
async def remove_tools_entry(title: str) -> dict:
    """Remove the ``tools`` entry named ``title`` and hot-reload.

    An unknown title is a 404; a title more than one entry carries is a 400, and nothing is removed.
    """
    return await _apply_entry_remove("tools", title)


@operation(
    summary="Add or replace agents config entries and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError],
    request_model=AgentsEntriesAdd,
    response_model=ApplyResponse,
)
async def add_agents_entries(entries: list[Any], replace: bool = False) -> dict:
    """Add ``entries`` to the manifest's ``agents`` section (``replace`` swaps colliding titles) and reload."""
    return await _apply_entries_add("agents", entries, replace)


@operation(
    summary="Remove one agents config entry by title and hot-reload",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    errors=[BadRequestError, NotFoundError],
    response_model=ApplyResponse,
)
async def remove_agents_entry(title: str) -> dict:
    """Remove the ``agents`` entry named ``title`` and hot-reload.

    An unknown title is a 404; a title more than one entry carries is a 400, and nothing is removed.
    """
    return await _apply_entry_remove("agents", title)
