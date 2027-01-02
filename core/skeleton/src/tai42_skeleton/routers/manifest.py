"""Manifest + MCP HTTP surface.

AUTHED thin adapters over operations in ``tai42_skeleton.operations.manifest`` (the
live manifest can embed connector tokens in MCP headers/env, so this whole surface
stays behind the credential):

- ``GET  /api/manifest``                     — the PRESERVED manifest MCP section + user tools (markers intact).
- ``GET  /api/manifest/preserved``           — the PRESERVED manifest view an MCP config editor reads.
- ``GET  /api/manifest/mcp-env-refs``         — the MCP section's !ENV marker refs (names + set/unset only).
- ``POST /api/manifest/replace``             — replace the WHOLE persisted manifest, fleet-wide (tier-2).
- ``POST /api/mcp-config``                   — replace the MCP section (build + persist).
- ``POST /api/mcp-config/entries``           — add/replace MCP entries by title (build + persist).
- ``DELETE /api/mcp-config/entries/{title}`` — remove one MCP entry by title (build + persist).
- ``PUT /api/mcp-config/entries/{title}/tool-filter`` — set a server's include/exclude by title (build + persist).
- ``PUT /api/mcp-config/entries/{title}/settings`` — set a server's own timeouts and depth (build + persist).
- ``POST /api/tools-config/entries``         — add/replace tools entries by title (build + persist).
- ``DELETE /api/tools-config/entries/{title}``— remove one tools entry by title (build + persist).
- ``POST /api/agents-config/entries``        — add/replace agents entries by title (build + persist).
- ``DELETE /api/agents-config/entries/{title}``— remove one agents entry by title (build + persist).
- ``POST /api/api-tools``                    — add/remove names on the api_tools include/exclude lists (tier-2).
- ``POST /api/mcp-config/secret-env``        — write a secret env value + its manifest !ENV marker together.
- ``GET  /api/mcp-config/schema``            — the JSON Schema for one MCP-config entry.
- ``GET  /api/mcp-status``                   — live MCP binding snapshot.
- ``GET  /api/mcp-status/failed``            — the MCP servers skipped by the viability check.
- ``POST /api/mcp-status/reload-failed``     — re-probe every failed MCP server.
- ``POST /api/mcp-status/{title}/reload``    — reload a single MCP server by title.
- ``GET  /api/mcp-status/{title}/advertised-tools`` — every tool one MCP server advertised at its bind,
  before the selection.
- ``POST /api/mcp-status/{title}/deregister``— detach a single MCP server's tools by title.

``GET /api/mcp-status/{title}/advertised-tools`` reads, for one manifest server by title, the
listing the answering worker bound it from; it never starts the server and reaches no other address.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import (
    read_json_object,
    read_optional_json_object,
    register_operation_route,
    validate_body,
)
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.manifest.api_tools import update_api_tools as _update_api_tools_op
from tai42_skeleton.operations.manifest.models import ManifestReplace, SetMcpSecretEnv
from tai42_skeleton.operations.manifest.reads import get_manifest as _get_manifest_op
from tai42_skeleton.operations.manifest.reads import get_manifest_preserved as _get_manifest_preserved_op
from tai42_skeleton.operations.manifest.reads import get_mcp_config_schema as _get_mcp_config_schema_op
from tai42_skeleton.operations.manifest.reads import get_mcp_env_refs as _get_mcp_env_refs_op
from tai42_skeleton.operations.manifest.reads import get_mcp_status as _get_mcp_status_op
from tai42_skeleton.operations.manifest.reads import list_failed_mcps as _list_failed_mcps_op
from tai42_skeleton.operations.manifest.runtime import deregister_mcp as _deregister_mcp_op
from tai42_skeleton.operations.manifest.runtime import list_mcp_advertised_tools as _list_mcp_advertised_tools_op
from tai42_skeleton.operations.manifest.runtime import reload_failed_mcps as _reload_failed_mcps_op
from tai42_skeleton.operations.manifest.runtime import reload_mcp as _reload_mcp_op
from tai42_skeleton.operations.manifest.runtime import update_manifest as _update_manifest_op
from tai42_skeleton.operations.manifest.secret_env import set_mcp_secret_env as _set_mcp_secret_env_op
from tai42_skeleton.operations.manifest.sections import add_agents_entries as _add_agents_entries_op
from tai42_skeleton.operations.manifest.sections import add_mcp_entries as _add_mcp_entries_op
from tai42_skeleton.operations.manifest.sections import add_tools_entries as _add_tools_entries_op
from tai42_skeleton.operations.manifest.sections import remove_agents_entry as _remove_agents_entry_op
from tai42_skeleton.operations.manifest.sections import remove_mcp_entry as _remove_mcp_entry_op
from tai42_skeleton.operations.manifest.sections import remove_tools_entry as _remove_tools_entry_op
from tai42_skeleton.operations.manifest.sections import set_mcp_config as _set_mcp_config_op
from tai42_skeleton.operations.manifest.sections import set_mcp_server_settings as _set_mcp_server_settings_op
from tai42_skeleton.operations.manifest.sections import set_mcp_tool_filter as _set_mcp_tool_filter_op

#: The manifest family's door.
API_MANIFEST_DOOR = DoorDeclaration(
    name="api:manifest",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="manifest",
    owner=__name__,
)
register_door(API_MANIFEST_DOOR)


async def _extract_mcp_config(request: Request) -> dict[str, Any]:
    """The MCP-config replacement body → the operation's flat ``mcp`` kwarg.

    The hand-authored 400s (malformed body, missing ``mcp`` list) are preserved here;
    a malformed ENTRY is validated by the operation (also a 400).
    """
    body = await read_json_object(request)
    if "mcp" not in body:
        raise BadRequestError("body must carry an 'mcp' list")
    return {"mcp": body["mcp"]}


def _entries_kwargs(body: dict) -> dict[str, Any]:
    """A shared add-entries body → op kwargs.

    An ``entries`` list (missing key or non-list → loud 400) plus an optional ``replace`` flag
    (absent → ``False``; present non-bool → loud 400 — an explicit bool check, never a truthy
    coercion). Emptiness is the op's check.
    """
    entries = body.get("entries")
    if not isinstance(entries, list):
        raise BadRequestError("body must carry an 'entries' list")
    replace = body.get("replace", False)
    if not isinstance(replace, bool):
        raise BadRequestError("'replace' must be a boolean")
    return {"entries": entries, "replace": replace}


async def _extract_mcp_entries(request: Request) -> dict[str, Any]:
    return _entries_kwargs(await read_json_object(request))


async def _extract_tools_entries(request: Request) -> dict[str, Any]:
    return _entries_kwargs(await read_json_object(request))


async def _extract_agents_entries(request: Request) -> dict[str, Any]:
    return _entries_kwargs(await read_json_object(request))


def _name_list(body: dict, field: str) -> list[str]:
    """One ``api_tools`` name-list field.

    Absent → ``[]``; present and not a list of strings → loud 400 naming the field.
    """
    value = body.get(field, [])
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise BadRequestError(f"'{field}' must be a list of strings")
    return value


async def _extract_api_tools_lists(request: Request) -> dict[str, Any]:
    """The api_tools list-edit body → the op's four flat name-list kwargs.

    Emptiness (all four empty) is the op's check.
    """
    body = await read_json_object(request)
    fields = ("include_add", "include_remove", "exclude_add", "exclude_remove")
    return {field: _name_list(body, field) for field in fields}


async def _optional_targets(request: Request) -> list[str] | None:
    """The optional ``targets`` fan-out restriction from a POST body.

    An ABSENT body (nothing sent) restricts nothing — ``targets=None`` fans out to the whole
    fleet. A body that IS sent must parse as a JSON object; a malformed body, a non-object
    body, or a ``targets`` that is not a list of worker-name strings is a loud 400, never a
    silent widening to the whole fleet.
    """
    body = await read_optional_json_object(request)
    if body is None:
        return None
    targets = body.get("targets")
    if targets is not None and (not isinstance(targets, list) or not all(isinstance(t, str) for t in targets)):
        raise BadRequestError("'targets' must be a list of worker names")
    return targets


async def _extract_targets(request: Request) -> dict[str, Any]:
    """A body carrying only the optional ``targets`` fan-out restriction (reload, reload-failed, deregister).

    ``title`` is a path param the adapter supplies.
    """
    return {"targets": await _optional_targets(request)}


async def _extract_failed_query(request: Request) -> dict[str, Any]:
    """The optional ``targets`` fan-out restriction from the query string.

    A GET carries it as a repeated ``?targets=`` param, never a body; absent → ``None``.
    """
    targets = request.query_params.getlist("targets")
    return {"targets": targets or None}


async def _extract_secret_env(request: Request) -> dict[str, Any]:
    """The combined secret-env body → the operation's flat kwargs.

    Preserves the door's hand-authored 400s (a mistyped field would otherwise answer 422): ``value``
    and ``manifest_pointer`` are required; the env KEY is EITHER an explicit ``key`` OR a
    ``key_hint`` (exactly one — the op enforces the choice and refuses a colliding key).
    """
    model = validate_body(SetMcpSecretEnv, await read_json_object(request), "secret-env body")
    return {
        "value": model.value,
        "key": model.key,
        "key_hint": model.key_hint,
        "manifest_pointer": model.manifest_pointer,
    }


async def _extract_manifest_replace(request: Request) -> dict[str, Any]:
    """The full-manifest replacement body → the operation's flat ``manifest_text``.

    The body carries the manifest TEXT verbatim (the PRESERVED view — ``!ENV`` markers
    intact); the operation loads and validates it. A body missing ``manifest_text`` (or
    a non-string one) is a loud 400 rather than the adapter's default 422.
    """
    model = validate_body(ManifestReplace, await read_json_object(request), "manifest")
    return {"manifest_text": model.manifest_text}


get_manifest = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_manifest_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/manifest",
    method="GET",
    action="read",
)

get_manifest_preserved = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_manifest_preserved_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/manifest/preserved",
    method="GET",
    action="read",
)

update_manifest = register_operation_route(
    tai42_app,
    operation_metadata_of(_update_manifest_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/manifest/replace",
    method="POST",
    context_extractor=_extract_manifest_replace,
    action="fenced",
)

set_mcp_config = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_mcp_config_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config",
    method="POST",
    context_extractor=_extract_mcp_config,
    action="fenced",
)

add_mcp_entries = register_operation_route(
    tai42_app,
    operation_metadata_of(_add_mcp_entries_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config/entries",
    method="POST",
    context_extractor=_extract_mcp_entries,
    action="fenced",
)

remove_mcp_entry = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_mcp_entry_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config/entries/{title}",
    method="DELETE",
    action="fenced",
)

set_mcp_tool_filter = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_mcp_tool_filter_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config/entries/{title}/tool-filter",
    method="PUT",
    action="fenced",
)

set_mcp_server_settings = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_mcp_server_settings_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config/entries/{title}/settings",
    method="PUT",
    action="fenced",
)

add_tools_entries = register_operation_route(
    tai42_app,
    operation_metadata_of(_add_tools_entries_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/tools-config/entries",
    method="POST",
    context_extractor=_extract_tools_entries,
    action="write",
)

remove_tools_entry = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_tools_entry_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/tools-config/entries/{title}",
    method="DELETE",
    action="write",
)

add_agents_entries = register_operation_route(
    tai42_app,
    operation_metadata_of(_add_agents_entries_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/agents-config/entries",
    method="POST",
    context_extractor=_extract_agents_entries,
    action="fenced",
)

remove_agents_entry = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_agents_entry_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/agents-config/entries/{title}",
    method="DELETE",
    action="fenced",
)

update_api_tools = register_operation_route(
    tai42_app,
    operation_metadata_of(_update_api_tools_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/api-tools",
    method="POST",
    context_extractor=_extract_api_tools_lists,
    action="fenced",
)

set_mcp_secret_env = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_mcp_secret_env_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config/secret-env",
    method="POST",
    context_extractor=_extract_secret_env,
    action="fenced",
)

get_mcp_env_refs = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_mcp_env_refs_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/manifest/mcp-env-refs",
    method="GET",
    action="read",
)

get_mcp_config_schema = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_mcp_config_schema_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-config/schema",
    method="GET",
    action="read",
)

get_mcp_status = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_mcp_status_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-status",
    method="GET",
    action="read",
)

list_failed_mcps = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_failed_mcps_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-status/failed",
    method="GET",
    context_extractor=_extract_failed_query,
    action="read",
)

reload_failed_mcps = register_operation_route(
    tai42_app,
    operation_metadata_of(_reload_failed_mcps_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-status/reload-failed",
    method="POST",
    context_extractor=_extract_targets,
    action="fenced",
)

reload_mcp = register_operation_route(
    tai42_app,
    operation_metadata_of(_reload_mcp_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-status/{title}/reload",
    method="POST",
    context_extractor=_extract_targets,
    action="fenced",
)

list_mcp_advertised_tools = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_mcp_advertised_tools_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-status/{title}/advertised-tools",
    method="GET",
    action="read",
)

deregister_mcp = register_operation_route(
    tai42_app,
    operation_metadata_of(_deregister_mcp_op),
    door=API_MANIFEST_DOOR.name,
    path="/api/mcp-status/{title}/deregister",
    method="POST",
    context_extractor=_extract_targets,
    action="fenced",
)

# A server's title may hold a slash: these doors match on the raw path, so an encoded ``%2F``
# stays inside its one segment.
tai42_app.http.use_raw_path_key("/api/mcp-config/entries/{title}")
tai42_app.http.use_raw_path_key("/api/tools-config/entries/{title}")
tai42_app.http.use_raw_path_key("/api/agents-config/entries/{title}")
tai42_app.http.use_raw_path_key("/api/mcp-status/{title}")
