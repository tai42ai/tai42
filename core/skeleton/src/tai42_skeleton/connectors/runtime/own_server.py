"""A connection's credential goes only to the server its connector defines.

The pure comparison both the run-time check and the managed-entry repair use, so what the check
refuses and what the repair rewrites cannot drift.
"""

from __future__ import annotations

from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.manifest import TaiMCPConfig

from tai42_skeleton.connectors.providers.registry import not_installed_message
from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server
from tai42_skeleton.manifest.transport import detect_transport


def own_server_refusal(config: TaiMCPConfig, descriptor: ConnectorDescriptor | None) -> str | None:
    """Why the managed entry ``config`` must not receive its connection's credential, or ``None``.

    An entry of a connector's sub-service that talks to a ``url`` (the transport its address field
    sets, which a stated ``type`` must agree with) must carry, exactly, the ``url`` ``descriptor``
    defines for that sub-service — the value the managed-entry builder copies verbatim. The entry of
    an item that uses another item's connector (no sub-service) serves its own installed server and
    is not checked, nor is any other entry. ``descriptor`` is ``None`` when no installed item ships
    the referenced connector.
    """
    ref = config.managed
    if ref is None:
        raise RuntimeError(f"config {config.title!r} is not connector-managed")
    if ref.sub_service is None or detect_transport(config.config) != "http":
        return None
    if descriptor is None:
        return not_installed_message(ref.connector_id)
    if ref.sub_service not in descriptor.sub_services:
        return f"connector {ref.connector_id!r} has no sub-service {ref.sub_service!r}"
    server = resolve_mcp_server(descriptor, ref.sub_service)
    if server.url is None:
        return f"connector {ref.connector_id!r} defines no http server for sub-service {ref.sub_service!r}"
    if server.url != config.config.url:
        return f"its url is not the one connector {ref.connector_id!r} defines for sub-service {ref.sub_service!r}"
    return None
