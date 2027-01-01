"""Manifest + MCP-status operations — ``/api/manifest*``, ``/api/mcp-config*``, ``/api/mcp-status*``.

A thin skin over the live-manifest admin surface (``tai42_app.admin``), the config
manager, the reload gate, and the worker bus (``instance.app.bus``). Two groups:

Reads (each returns its shape directly; the adapter envelopes it):

* ``get_manifest`` — the PRESERVED persisted manifest's MCP section, user tools and extension
  settings (``!ENV`` markers intact; no resolved value leaves on the wire).
* ``get_manifest_preserved`` — the same preserved view (MCP section, user tools and extension
  settings) behind the explicit ``/api/manifest/preserved`` door an MCP config editor reads.
* ``get_mcp_config_schema`` — the JSON Schema for one MCP-config entry.
* ``get_mcp_status`` — the live MCP binding snapshot.
* ``list_failed_mcps`` — the MCP servers skipped by the viability check; a query op
  over the bus, so every worker's list arrives as its per-worker report payload.
* ``list_mcp_advertised_tools`` — every tool one MCP server advertised at its bind, before the
  selection, read from the listing the answering worker bound it from; it never starts the server.

Mutations cross the single :class:`~tai42_skeleton.config.service.service.ConfigService`
pipeline (validate → build → persist → broadcast) or, for pure runtime ops,
the shared :func:`~tai42_skeleton.operations._broadcast.broadcast` primitive. Each is
``destructive`` + ``reload_gated`` and its response embeds the per-worker fleet
report as a ``fanout`` summary:

* ``set_mcp_config`` — replace the manifest's MCP section, persist, and reload the fleet.
* ``set_mcp_tool_filter`` — set the ``include``/``exclude`` of one MCP entry, or of one installed connector's
  mounted server, persist, and reload the fleet.
* ``set_mcp_server_settings`` — set one MCP server's own timeouts and schema depth, persist, and reload the fleet.
* ``set_mcp_secret_env`` — write a secret env value AND its ``!ENV ${KEY}`` manifest marker
  together (the combined ``apply_env_and_change`` pipeline), persist, and reload the fleet.
* ``reload_mcp`` — re-probe a single MCP server by title (all workers, or only
  ``targets``). An unknown title is a loud 404.
* ``update_manifest`` — replace the WHOLE persisted manifest and reload the whole
  fleet. Authority-changing (it governs ``api_tools`` + module loading), so it is
  tier-2 (off the default MCP surface, includable).
* ``reload_failed_mcps`` — re-probe every failed MCP server.
* ``deregister_mcp`` — detach a single MCP server's tools by title.

The one response shape every ConfigService writer returns from an
:class:`~tai42_skeleton.config.service.results.ApplyResult` is built by
:func:`~tai42_skeleton.operations._broadcast.apply_response`.
"""

from __future__ import annotations

from importlib import import_module

# The manifest operations register at import.
import_module("tai42_skeleton.operations.manifest.api_tools")
import_module("tai42_skeleton.operations.manifest.reads")
import_module("tai42_skeleton.operations.manifest.runtime")
import_module("tai42_skeleton.operations.manifest.secret_env")
import_module("tai42_skeleton.operations.manifest.sections")
