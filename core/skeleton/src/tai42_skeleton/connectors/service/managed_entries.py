"""The managed manifest entries of an installed connector: one per item and sub-service.

Each sub-service of the connector an item ships is mounted once for everyone as the entry titled
``<item>_<sub_service>``, whose ``managed`` back-reference names the connector and the
sub-service; the acting principal's connection is resolved on each request, so the entry carries
no credential and names no connection. The install writes the entries with the item and the
uninstall removes them by title.
"""

from __future__ import annotations

from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.manifest import TaiMCPConfig

from tai42_skeleton.connectors.runtime.launch import mcp_config_for, resolve_mcp_server


def managed_title(item: str, sub_service: str) -> str:
    """The manifest title of an item's managed entry for ``sub_service``: ``<item>_<sub_service>``."""
    return f"{item}_{sub_service}"


def managed_entries(item: str, descriptor: ConnectorDescriptor) -> list[TaiMCPConfig]:
    """The managed entries of the connector ``item`` ships, one per sub-service in the connector's order."""
    return [
        TaiMCPConfig(
            title=managed_title(item, sub_service),
            config=mcp_config_for(resolve_mcp_server(descriptor, sub_service)),
            managed=ConnectorRef(connector_id=descriptor.id, sub_service=sub_service),
        )
        for sub_service in descriptor.sub_services
    ]
