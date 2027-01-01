"""The one writer of a connector's mounted server's settings, as the manifest's per-entry doors use it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_skeleton.app import instance
from tai42_skeleton.config.service.results import ApplyResult
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.connectors.fleet import remount_on_every_worker
from tai42_skeleton.connectors.managed_listing import MountedServer
from tai42_skeleton.connectors.providers.registry import MarketplaceSource
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.operations._broadcast import apply_response


def installed_mounted_server(title: str) -> MountedServer | None:
    """The mounted server ``title`` of an installed item's connector; ``None`` for any other title.

    A custom connector's is any other: the selection of its tools is its maker's, made on the connector.
    """
    server = instance.app._mounted_servers.get(title)
    return server if server is not None and isinstance(server.connector.source, MarketplaceSource) else None


async def write_mounted_server_settings(
    server: MountedServer, edit: Callable[[MountedServer], MountedServerSettings]
) -> dict[str, Any]:
    """Store what ``edit`` makes of ``server``'s settings, then re-mount its connector's servers on every worker.

    ``edit`` and the refusals: :meth:`~tai42_skeleton.config.service.service.ConfigService.persist_mounted_settings`.
    Once stored, a re-mount that fails here still reaches the other workers and raises
    :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError`. Answers :func:`apply_response`'s shape;
    no setting is loaded and no worker restarts for it.
    """
    connector_id = server.ref.connector_id
    release_error = await ConfigService.from_app().persist_mounted_settings(connector_id, server.title, edit)
    return apply_response(
        ApplyResult(
            fleet=await remount_on_every_worker(connector_id),
            local={"status": "ok", "env_keys": 0},
            span_release_error=release_error,
        )
    )
