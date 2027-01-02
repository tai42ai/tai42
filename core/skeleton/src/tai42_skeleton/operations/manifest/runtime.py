"""Pure runtime fleet MCP ops: reload one/all, replace the manifest, deregister one."""

from __future__ import annotations

from typing import Any, cast

from tai42_contract.app import tai42_app
from tai42_contract.errors import UnavailableError
from tai42_contract.manifest import MCPServerOwnSettings
from tai42_contract.manifest.errors import McpListingUnavailableError
from tai42_contract.responses import ApplyResponse
from tai42_kit.utils.data import load_manifest

from tai42_skeleton.app.boot_rules import translate_config_invariants
from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.app.bus.ops import DeregisterMcp, ReloadFailedMcps, ReloadMcp
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.manifest.refusals import InvalidManifestError, parse_manifest_text
from tai42_skeleton.operations._broadcast import apply_response, broadcast
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, UpstreamError
from tai42_skeleton.operations.listing_failure import listing_failure
from tai42_skeleton.operations.response_models.manifest import McpAdvertisedTools

from .models import ManifestReplace, McpTargets
from .reads import custom_connector_names, mounted_server_in_reach


async def _stored_settings(title: str) -> dict[str, Any]:
    """The ``include`` and ``exclude`` lists, in served names, and the own settings of the MCP server ``title``.

    The server is the live manifest's entry or a mounted server of a connector in the caller's reach;
    any other title is a 404.
    """
    for entry in tai42_app.admin.live_manifest.get("mcp", []):
        if entry.get("title") == title:
            return {
                "include": list(entry.get("include") or []),
                "exclude": list(entry.get("exclude") or []),
                **{field: entry.get(field) for field in MCPServerOwnSettings.model_fields},
            }
    server = await mounted_server_in_reach(title)
    if server is None:
        raise NotFoundError(f"unknown mcp title {title!r}")
    settings = server.settings
    return {
        "include": [server.served_name(name) for name in settings.include],
        "exclude": [server.served_name(name) for name in settings.exclude],
        **settings.model_dump(include=set(MCPServerOwnSettings.model_fields)),
    }


@operation(
    summary="Reload a single MCP server by title",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    errors=[NotFoundError],
    request_model=McpTargets,
    response_model=FleetResult,
)
async def reload_mcp(title: str, targets: list[str] | None = None) -> Any:
    """Re-probe a single MCP server by ``title`` (unknown title → loud 404) and reattach it.

    A connector's mounted server has a title too; one of a connector out of the caller's reach is unknown.

    Applied on this worker through the gate and broadcast to the fleet (all workers, or only
    ``targets``); the response embeds the per-worker fleet report. A worker's outcome has
    ``status`` ``ok``, or ``unavailable`` when the probe failed. A failed probe, or a bind that
    fails after a good probe, is recorded as the server's failure and reads back from
    ``GET /api/mcp-status/failed``; the failed bind raises, and if the local reload raises
    nothing is broadcast. A connector's managed entry is asked with no credential, its listing
    kept or not: an answer replaces the kept listing; any failure leaves a kept listing bound,
    and with none kept a refusal records the entry as needing a connection.
    """
    await _stored_settings(title)
    return await broadcast(
        ReloadMcp(op="reload_mcp", title=title),
        targets,
        lambda: reload_gate.run(lambda: tai42_app.admin.reload_mcp(title), reimports=False),
    )


@operation(
    summary="List the tools an MCP server advertised at its bind",
    tags=["manifest"],
    errors=[NotFoundError, UnavailableError, UpstreamError],
    response_model=McpAdvertisedTools,
)
async def list_mcp_advertised_tools(title: str) -> dict[str, Any]:
    """Every tool MCP server ``title`` advertised at its bind on this worker, with what the entry sets.

    The rows cover the whole listing, before the selection. ``unadvertised`` names the entries of
    the set list (``include`` when non-empty, else ``exclude``) that no advertised tool carries, in
    stored order. ``call_timeout_seconds``, ``probe_timeout_seconds`` and ``schema_max_depth`` are the
    server's own, ``None`` where the installation's applies. The read answers from the listing this
    worker bound the server from and never starts the server. A connector's mounted server answers as
    an entry does, with its own lists, and a custom connector's with its ``display_name`` and
    ``owner_display_name``, ``None`` for any other server.
    Unknown title, or a mounted server of a connector out of the caller's reach → 404; a server whose start is
    in progress → 503 with ``code`` ``mcp-server-starting``; a server this worker has not loaded →
    503 with ``code`` ``mcp-server-not-loaded``; a server this worker holds no listing for, whose
    last start or bind failed → 502 with the recorded cause.
    """
    settings = await _stored_settings(title)
    try:
        tools = await tai42_app.admin.advertised_mcp_tools(title)
    except LookupError as exc:
        raise NotFoundError(str(exc)) from exc
    except McpListingUnavailableError as exc:
        raise listing_failure(f"mcp server {title!r} did not list its tools", exc) from exc
    advertised = {row["name"] for row in tools}
    names = (await custom_connector_names([title])).get(title, {})
    return {
        "title": title,
        "display_name": names.get("display_name"),
        "owner_display_name": names.get("owner_display_name"),
        **settings,
        "tools": tools,
        "unadvertised": [name for name in (settings["include"] or settings["exclude"]) if name not in advertised],
    }


@operation(
    summary="Replace the whole manifest, persist, and reload the fleet",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    holds_writer_exit=True,
    authority_changing=True,
    errors=[BadRequestError, ConflictError, UnavailableError, UpstreamError],
    request_model=ManifestReplace,
    response_model=ApplyResponse,
)
async def update_manifest(manifest_text: str) -> Any:
    """Replace the WHOLE manifest fleet-wide and persist it.

    The posted ``manifest_text`` is the PRESERVED view (``!ENV`` markers intact); the
    server loads it to the preserved document and pushes it through the pipeline —
    validate the RESOLVED projection, build it on this worker, persist verbatim (no secret
    bakes to disk), and broadcast the reload so every worker re-reads the persisted
    store. A config the server cannot start with is refused with a 400 naming the cause,
    nothing written. The response embeds the per-worker fleet report as its ``fanout`` summary.
    A persisted replacement reaches the whole fleet, so there is no ``targets``.

    Authority-changing — the manifest governs ``api_tools`` + module loading — so it
    is off the default MCP surface (tier 2), projectable via an explicit
    ``api_tools.include``.
    """
    try:
        document = cast("dict[str, Any]", parse_manifest_text(load_manifest, manifest_text, "the posted text"))
    except InvalidManifestError as exc:
        raise BadRequestError(f"invalid manifest: {exc}") from None
    with translate_config_invariants(BadRequestError):
        try:
            result = await ConfigService.from_app().apply_replace(document)
        except ValueError as exc:
            raise BadRequestError(f"invalid manifest: {exc}") from None
        return apply_response(result)


@operation(
    summary="Re-probe every failed MCP server",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    request_model=McpTargets,
    response_model=FleetResult,
)
async def reload_failed_mcps(targets: list[str] | None = None) -> Any:
    """Re-probe every MCP server currently in the failed list and attach the ones now viable.

    Each server is asked with no credential, as the single-server reload asks it.

    Applied on this worker through the gate and broadcast to the fleet (all workers, or only
    ``targets``); the response embeds the per-worker fleet report.
    """
    # The re-probe pass is awaited on the serving loop through the gate.
    return await broadcast(
        ReloadFailedMcps(op="reload_failed_mcps"),
        targets,
        lambda: reload_gate.run(tai42_app.admin.reload_failed_mcps, reimports=False),
    )


@operation(
    summary="Detach a single MCP server's tools by title",
    tags=["manifest"],
    destructive=True,
    reload_gated=True,
    request_model=McpTargets,
    response_model=FleetResult,
)
async def deregister_mcp(title: str, targets: list[str] | None = None) -> Any:
    """Detach a single MCP server's tools (by manifest title) without touching the other servers.

    The removal counterpart of ``reload_mcp``. Applied on this worker through the gate and
    broadcast to the fleet (all workers, or only ``targets``); the response embeds the per-worker
    fleet report.
    """
    # The detach is awaited on the serving loop through the gate.
    return await broadcast(
        DeregisterMcp(op="deregister_mcp", title=title),
        targets,
        lambda: reload_gate.run(lambda: tai42_app.admin.deregister_mcp(title), reimports=False),
    )
