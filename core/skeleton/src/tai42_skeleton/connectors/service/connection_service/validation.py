"""Client-input validators for the connection lifecycle.

The return-URL shape, the ways a connector offers and the one a
connect names, a way's fields, sub-service membership and launchability.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay
from tai42_kit.settings import present_env_value

from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server
from tai42_skeleton.plugins.settings import hosted_ui_settings, is_same_origin_path


class WayFieldError(ValueError):
    """A ``fields`` key refused against a way: ``key`` the field, ``way`` the way's id."""

    def __init__(self, message: str, *, key: str, way: str) -> None:
        """Carry ``message`` as the refusal's text."""
        super().__init__(message)
        self.key = key
        self.way = way


class UnknownWayFieldError(WayFieldError):
    """A key the way does not declare."""

    def __init__(self, *, key: str, way: str) -> None:
        """Refuse ``key`` as no field of ``way``."""
        super().__init__(f"{key} is not a field of way {way}", key=key, way=way)


class MissingWayFieldError(WayFieldError):
    """A required field of the way with no value."""

    def __init__(self, *, key: str, way: str) -> None:
        """Refuse ``key``, a required field of ``way``, as missing."""
        super().__init__(f"{key} is required", key=key, way=way)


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


def offered_ways(descriptor: ConnectorDescriptor) -> list[ConnectorWay]:
    """The ways ``descriptor`` offers here: one that names a ``setting`` only while the deployment sets it."""
    return [
        way for way in descriptor.ways if way.setting is None or present_env_value(os.environ, way.setting) is not None
    ]


def resolve_way(descriptor: ConnectorDescriptor, way_id: str) -> ConnectorWay:
    """The way ``way_id`` of those ``descriptor`` offers; any other is a ``ValueError`` (400)."""
    way = next((way for way in offered_ways(descriptor) if way.id == way_id), None)
    if way is None:
        raise ValueError(f"{way_id} is not a way of connector {descriptor.id}")
    return way


def validate_fields(way: ConnectorWay, fields: Mapping[str, str]) -> dict[str, str]:
    """The values ``fields`` gives ``way``'s fields, validated whole; an empty value is left out.

    A key the way does not declare is :class:`UnknownWayFieldError`, a required field with no value
    :class:`MissingWayFieldError`, each carrying the key and the way. A ``none`` way takes no fields.
    """
    if way.credential.kind == "none" and fields:
        raise ValueError(f"way {way.id} takes no fields")
    declared = {field.key for field in way.credential.fields}
    for key in fields:
        if key not in declared:
            raise UnknownWayFieldError(key=key, way=way.id)
    for field in way.credential.fields:
        if field.required and not fields.get(field.key):
            raise MissingWayFieldError(key=field.key, way=way.id)
    return {key: value for key, value in fields.items() if value}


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
