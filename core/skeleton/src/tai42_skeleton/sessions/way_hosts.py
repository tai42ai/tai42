"""A session's way hosts at its create: the hosts of the way of the one sign-in credential the resolver's order reaches.

The order is one of existence — the owner's own connection of the kind's sign-in connector, else
the deployment's shared one, else the fall-back setting's value —; the credential's state is not
read and nothing is refreshed, since the create hands nothing out. Only the way's non-secret field
values are read.
"""

from __future__ import annotations

from tai42_contract.agent_kinds import AgentKind
from tai42_contract.connectors import expand_way_hosts
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay

from tai42_skeleton.connectors.runtime.resolver import chosen_signin_record
from tai42_skeleton.connectors.service.connection_service.validation import installed_connector
from tai42_skeleton.sessions.signin_order import SigninFallback, signin_credential


class WayHostsUnreadError(Exception):
    """The session's sign-in credential could not be read for its way hosts; the text says why."""


def _non_secret_keys(way: ConnectorWay) -> set[str]:
    return {field.key for field in way.credential.fields if not field.secret}


def _connection_way_hosts(record: ConnectionRecord, connector: ConnectorDescriptor) -> list[str]:
    way = connector.way(record.way)
    if way is None:
        raise ValueError(
            f"connection {record.connection_id}: way {record.way} is not a way of connector {connector.id}"
        )
    stored = record.config_values
    values = {key: stored[key].get_secret_value() for key in _non_secret_keys(way) if key in stored}
    return expand_way_hosts(way.hosts, values)


def _fallback_way_hosts(fallback: SigninFallback, connector: ConnectorDescriptor) -> list[str]:
    credential = fallback.credential
    way = connector.way(credential.way)
    assert way is not None  # noqa: S101 (the order reads the value as a credential of this installed connector)
    non_secret = _non_secret_keys(way)
    return expand_way_hosts(way.hosts, {key: held for key, held in credential.fields.items() if key in non_secret})


async def _read_way_hosts(connector_id: str, kind: AgentKind, owner: str) -> list[str]:
    connector = installed_connector(connector_id).connector
    credential = await signin_credential(connector_id, kind.signin_fallback_setting, owner, chosen_signin_record)
    if credential is None:
        return []
    if isinstance(credential, SigninFallback):
        return _fallback_way_hosts(credential, connector)
    return _connection_way_hosts(credential, connector)


async def session_way_hosts(kind: AgentKind, owner: str) -> list[str]:
    """The host names the way of ``owner``'s one sign-in credential for ``kind`` expands to; ``[]`` for none reached.

    Any failure to read the credential raises :class:`WayHostsUnreadError` with its text.
    """
    connector_id = kind.signin_connector
    if connector_id is None:
        return []
    try:
        return await _read_way_hosts(connector_id, kind, owner)
    except Exception as exc:
        raise WayHostsUnreadError(str(exc) or type(exc).__name__) from exc


__all__ = ["WayHostsUnreadError", "session_way_hosts"]
