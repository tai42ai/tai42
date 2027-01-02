"""The view of a connection the ``/api/connections`` routes answer: its facts, and what they are to the caller.

A view never carries a token or a secret value. What it says to its reader beside the record's facts:
why they may not use its connector, the owner's display name, and — to the owner alone — the field
values its way declares as not secret, the one part of a connection's secrets a view opens.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.models import ConnectionFacts, ConnectionRecord, ConnectionView
from tai42_contract.connectors.store import StoredConnection

from tai42_skeleton.access_control.management import principal_display_names, shown_principal_name
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, get_connector, unusable_connectors
from tai42_skeleton.connectors.store.persistence import open_record_or_none
from tai42_skeleton.ownership.check import acting_owns


async def stored_connection_views(
    connections: Sequence[StoredConnection], unusable: Mapping[str, str]
) -> list[ConnectionView]:
    """The views of ``connections``; ``unusable`` holds the refusal of each connector the caller may not use."""
    if not connections:
        return []
    names = await principal_display_names()
    return [
        _view(
            connection.facts,
            unusable,
            names.get(connection.facts.owner, connection.facts.owner),
            lambda connection=connection: open_record_or_none(connection),
        )
        for connection in connections
    ]


async def stored_connection_view(
    connection: StoredConnection, *, shown: Mapping[str, ConnectorEntry] | None = None
) -> ConnectionView:
    """The view of ``connection``; ``shown`` holds the connectors a list shows the caller, where they were read."""
    return await _view_of_one(connection.facts, lambda: open_record_or_none(connection), shown)


async def record_view(record: ConnectionRecord) -> ConnectionView:
    """The view of ``record``, a connection already opened."""
    return await _view_of_one(record, lambda: record)


async def _view_of_one(
    facts: ConnectionFacts,
    opened: Callable[[], ConnectionRecord | None],
    shown: Mapping[str, ConnectorEntry] | None = None,
) -> ConnectionView:
    unusable = await unusable_connectors([facts.connector_id], acting_principal(), shown=shown)
    return _view(facts, unusable, await shown_principal_name(facts.owner), opened)


def _view(
    facts: ConnectionFacts,
    unusable: Mapping[str, str],
    owner_name: str,
    opened: Callable[[], ConnectionRecord | None],
) -> ConnectionView:
    """The view of ``facts``, whose owner is shown as ``owner_name``."""
    return ConnectionView(
        connection_id=facts.connection_id,
        connector_id=facts.connector_id,
        connector_display_name=facts.connector_display_name,
        way=facts.way,
        kind=facts.kind,
        owner=facts.owner,
        owner_display_name=owner_name,
        visibility=facts.visibility,
        shared_with="*" if facts.shared else None,
        account_identity=facts.account_identity,
        details=facts.details,
        settings=facts.settings,
        state=facts.state,
        state_text=facts.state_text,
        vendor_revocation=facts.vendor_revocation,
        unavailable=unusable.get(facts.connector_id),
        holds_slot=facts.single,
        enabled_sub_services=facts.enabled_sub_services,
        granted_scopes=facts.granted_scopes,
        scopes_wanted=facts.scopes_wanted,
        access_token_expires_at=facts.access_token_expires_at,
        grant=facts.grant,
        values=_plain_values(facts, opened) if acting_owns(facts) else None,
        created_at=facts.created_at,
        credential_written_at=facts.credential_written_at,
    )


def _plain_values(facts: ConnectionFacts, opened: Callable[[], ConnectionRecord | None]) -> dict[str, str]:
    """The values ``facts``' connection holds of the fields its way declares as not secret, opened only for those.

    A connection whose secrets cannot be read shows none: its owner still reads the rest of it.
    """
    plain = _plain_fields(facts)
    if not plain or facts.state == "revoked":
        return {}
    record = opened()
    if record is None:
        return {}
    return {key: record.config_values[key].get_secret_value() for key in plain if key in record.config_values}


def _plain_fields(facts: ConnectionFacts) -> list[str]:
    """The keys of the fields not secret of the way ``facts``' connection was made under; none where it is gone."""
    try:
        descriptor = get_connector(facts.connector_id).descriptor
    except KeyError:
        return []
    way = descriptor.way(facts.way)
    return [] if way is None else [field.key for field in way.credential.fields if not field.secret]
