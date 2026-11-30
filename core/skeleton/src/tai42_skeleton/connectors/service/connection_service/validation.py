"""Client-input validators for the connection lifecycle.

Return-URL shape, the way a connect names, a form way's fields, sub-service membership and
launchability.
"""

from __future__ import annotations

from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay

from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server
from tai42_skeleton.plugins.settings import hosted_ui_settings, is_same_origin_path


def _validate_return_url(value: str | None) -> str:
    """The same-origin path to land on after consent; ``None`` is the declared connections page.

    The declared page is judged by its own setting under the same rule, so only a caller-sent
    value is judged here.
    """
    if value is None:
        return hosted_ui_settings().connectors_path
    if not is_same_origin_path(value):
        raise ValueError(f"return_url must be a same-origin path beginning with '/': {value!r}")
    return value


def resolve_way(connector: ConnectorDescriptor, way: str | None) -> ConnectorWay:
    """The way a connect takes: the one ``way`` names, else the connector's one way.

    A ``way`` the connector does not declare, or none named where it declares several, is refused
    (``ValueError``, a 400); a body naming no way is never read as any way.
    """
    if way is not None:
        found = connector.way(way)
        if found is None:
            raise ValueError(f"connector {connector.id} declares no way {way}")
        return found
    if len(connector.ways) == 1:
        return connector.ways[0]
    choices = ", ".join(f"{candidate.id} ({candidate.label})" for candidate in connector.ways)
    raise ValueError(f"connector {connector.id} declares {len(connector.ways)} ways; name one in way: {choices}")


def validate_fields(way: ConnectorWay, fields: dict[str, str]) -> None:
    """Validate a connect's ``fields`` whole against ``way``'s: each required one present, no other key.

    An ``oauth`` way declares no field, so any field given to it is refused the same way.
    """
    declared = {field.key for field in way.credential.fields}
    for key in fields:
        if key not in declared:
            raise ValueError(f"{key} is not a field of way {way.id}")
    for field in way.credential.fields:
        if field.required and not fields.get(field.key):
            raise ValueError(f"{field.key} is required")


def _validate_sub_services(descriptor: ConnectorDescriptor, sub_services: list[str]) -> None:
    """Refuse a sub-service the connector does not offer, or whose launch the resolver refuses.

    Each chosen sub-service's MCP server is resolved now, so a launch the resolver refuses (an
    unknown pkg_manager, a value that would read as a launcher flag) is rejected before any record
    or flow state is written.
    """
    extra = set(sub_services) - set(descriptor.sub_services.keys())
    if extra:
        raise ValueError(f"unknown sub-services for connector {descriptor.id!r}: {sorted(extra)}")
    for sub_id in sub_services:
        resolve_mcp_server(descriptor, sub_id)
