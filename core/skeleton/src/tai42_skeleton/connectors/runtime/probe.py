"""Pull-based reachability check for a managed sub-service's MCP server.

:func:`probe` — bool liveness for the API status path (never the tool-call hot
path). Best-effort: it never raises and logs at DEBUG.

It opens the same MCP transport the runtime uses for the sub-service and runs the
MCP handshake plus a ``tools/list`` round-trip as an MCP start
(:func:`~tai42_skeleton.tools.mcp_start.start_listing`), waiting a short time for the
answer. A start still in progress when the wait ends reads as not live, but it is never
torn down for that: it goes on up to the server's start budget, closes its
client itself, and its late outcome is logged at INFO. With no serving loop bound (a forked
job child), the start runs on the probe's own loop and the probe waits it out instead. A
probe of the same config while such a start is in flight joins it instead of starting the
server again. The
credential is applied by :func:`prepare_managed_request`, the preparation every
managed dispatch uses: an OAuth token rides the ``authorization`` header on http,
a form connection's fields merge into the headers (http) or the launch env (stdio).
A stdio OAuth token travels per call in ``_meta``, which ``initialize`` and
``tools/list`` do not carry, so a stdio child answers the probe without it.
Liveness is "the server initialised and answered".

The client is a start's (:class:`~tai42_skeleton.tools.mcp_start.StartClient`), taken
``fresh=True`` — a one-shot client built outside the shared pool and closed on exit, so
a probe (which may spawn a stdio child) never holds or leaks a shared-pool connection,
and its connect is bounded by the start budget alone.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.manifest import TaiMCPConfig
from tai42_kit.clients import client_ctx

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.managed_listing import mounted_title
from tai42_skeleton.connectors.runtime.launch import mcp_config_for, resolve_mcp_server
from tai42_skeleton.connectors.token_injection import ManagedAuth, prepare_managed_request
from tai42_skeleton.tools.mcp_start import StartClient, StartId, outcome_text, start_listing

logger = logging.getLogger(__name__)

# How long a liveness probe waits for the server start; the start itself goes on up to the start budget.
_PROBE_WAIT_SECONDS = 5.0

# Names a liveness probe's start: a probe of a config whose probe is in flight joins that start.
_PROBE_KEY = "connector-liveness-probe"


def _build_probe_config(descriptor: ConnectorDescriptor, sub_service: str, auth: ManagedAuth | None) -> TaiMCPConfig:
    """Build the MCP transport config for a liveness probe of ``sub_service``.

    The base entry comes from the descriptor's server alone; ``auth`` is applied by the managed
    request preparation. Read-only: no refresh, no retry.
    """
    server = resolve_mcp_server(descriptor, sub_service)
    base = TaiMCPConfig(title=f"probe_{descriptor.id}_{sub_service}", config=mcp_config_for(server))
    return prepare_managed_request(base, auth, server.type)[0]


def _probe_client(config: TaiMCPConfig):
    """A one-shot MCP client for ``config`` (built off-pool, closed on exit)."""
    return client_ctx(StartClient, config=config.model_dump(mode="json"), fresh=True)


def _start_budget(descriptor: ConnectorDescriptor, sub_service: str) -> float:
    """The start budget in force for the mounted server of ``sub_service``; the installation's where none is held."""
    server = instance.app._mounted_servers.get(mounted_title(descriptor, sub_service))
    return entry_settings(None if server is None else server.config).probe_timeout_seconds


def is_probed(descriptor: ConnectorDescriptor, sub_service: str) -> bool:
    """Whether a read of a connection may probe ``sub_service``: a ``sandbox`` server's answer would start it."""
    declared = descriptor.sub_services.get(sub_service)
    server = None if declared is None else declared.mcp_server
    return server is None or server.type != "sandbox"


async def probe(
    descriptor: ConnectorDescriptor,
    sub_service: str,
    *,
    auth: ManagedAuth | None = None,
) -> bool:
    """Return whether the MCP server for ``sub_service`` is currently live.

    Opens the MCP transport, completes ``initialize`` + ``tools/list`` within a
    short wait, and returns whether the server answered. Works for both stdio
    and http sub-services; ``auth`` is the resolved managed credential, or ``None``
    to inject nothing.

    Never raises: any error (unknown sub-service, transport failure, spawn
    failure, a start still in progress when the wait ends) is logged at DEBUG and
    reported as unreachable.
    """
    if sub_service not in descriptor.sub_services:
        logger.debug(
            "connectors: probe — unknown sub_service %r for connector %s",
            sub_service,
            descriptor.id,
        )
        return False

    def late(_start: StartId, outcome: Any) -> None:
        logger.info(
            "connectors: probe of %s/%s finished after its wait: %s",
            descriptor.id,
            sub_service,
            outcome_text(outcome),
        )

    try:
        config = _build_probe_config(descriptor, sub_service, auth)

        async def run() -> None:
            async with _probe_client(config) as client:
                await client.list_tools()

        await start_listing(
            run,
            title=config.title,
            key=(_PROBE_KEY, config.model_dump_json()),
            wait=_PROBE_WAIT_SECONDS,
            lifetime=_start_budget(descriptor, sub_service),
            on_late_outcome=late,
        )
    except Exception:
        logger.debug(
            "connectors: probe — %s sub_service %s unreachable",
            descriptor.id,
            sub_service,
            exc_info=True,
        )
        return False
    return True
