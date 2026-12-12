"""A session's way hosts at its create: the hosts of the way of the one sign-in credential the resolver's order reaches.

The order is one of existence — the owner's own connection of the kind's sign-in connector, else
the deployment's shared one, else the fall-back setting's value —; the credential's state is not
read and nothing is refreshed, since the create hands nothing out. Only the way's non-secret field
values are read.
"""

from __future__ import annotations

import os

from tai42_contract.agent_kinds import AgentKind
from tai42_contract.connectors import ConnectionRefusedByResolverError, expand_way_hosts
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay
from tai42_kit.settings.base import present_env_value

from tai42_skeleton.connectors.providers.registry import get_connector, not_installed_message
from tai42_skeleton.connectors.runtime.resolver import chosen_signin_record
from tai42_skeleton.sessions.signin_fallback import signin_fallback_value


class WayHostsUnreadError(Exception):
    """The session's sign-in credential could not be read for its way hosts; the text says why."""


def _non_secret_keys(way: ConnectorWay) -> set[str]:
    return {field.key for field in way.credential.fields if not field.secret}


def _connection_way_hosts(record: ConnectionRecord, connector: ConnectorDescriptor) -> list[str]:
    way = connector.way(record.way)
    if way is None:
        raise WayHostsUnreadError(
            f"connection {record.connection_id}: way {record.way} is not a way of connector {connector.id}"
        )
    stored = record.config_values
    values = {key: stored[key].get_secret_value() for key in _non_secret_keys(way) if key in stored}
    return expand_way_hosts(way.hosts, values)


async def session_way_hosts(kind: AgentKind, owner: str) -> list[str]:
    """The host names the way of ``owner``'s one sign-in credential for ``kind`` expands to; ``[]`` for none reached.

    A credential that cannot be read raises :class:`WayHostsUnreadError` with its text.
    """
    connector_id = kind.signin_connector
    if connector_id is None:
        return []
    try:
        connector = get_connector(connector_id).connector
        record = await chosen_signin_record(connector_id, owner)
    except KeyError as exc:
        raise WayHostsUnreadError(not_installed_message(connector_id)) from exc
    except ConnectionRefusedByResolverError as exc:
        raise WayHostsUnreadError(str(exc)) from exc
    if record is not None:
        return _connection_way_hosts(record, connector)
    setting = kind.signin_fallback_setting
    value = None if setting is None else present_env_value(os.environ, setting)
    if setting is None or value is None:
        return []
    try:
        fallback = signin_fallback_value(setting, connector, value)
    except ValueError as exc:
        raise WayHostsUnreadError(str(exc)) from exc
    way = connector.way(fallback.way)
    assert way is not None  # noqa: S101 (signin_fallback_value refuses a value naming no way of the connector)
    non_secret = _non_secret_keys(way)
    values = {key: held for key, held in fallback.fields.items() if key in non_secret}
    return expand_way_hosts(way.hosts, values)


__all__ = ["WayHostsUnreadError", "session_way_hosts"]
