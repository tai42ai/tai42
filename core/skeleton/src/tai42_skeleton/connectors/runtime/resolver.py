"""The resolver — the one place a connection is chosen and handed out, at the moment of use.

A principal's candidates among the connections of a connector are, on a ``one`` connector, their own
holding their private slot, else the one holding the shared slot; on a ``many`` connector, those not
``revoked`` among their own and the shared ones. ``resolve_connection`` serves the candidate of a
use, ``resolve_signin_connection`` a sign-in's. ``resolve_named_connection`` serves the connection a
listing act names, which must be the principal's own or a shared one, ``resolve_shared_connection``
the one a setting names, which must be shared, ``resolve_own_connection`` the principal's private
one alone. ``resolve_by_account`` and ``resolve_by_id`` serve a connection with no principal bound and
answer a refusal instead of raising it.

Each refuses a connection whose connector the principal it resolves for may not use (with no
principal: one the registry does not hold), then applies the one state rule
(:func:`~tai42_skeleton.connectors.runtime.refresh.serve_record`: ``connected`` used, ``expired``
refreshed and used or refused, ``revoked`` and ``error`` refused), the refusal naming whose
connection it is. Every refusal is a
:class:`~tai42_contract.connectors.errors.ConnectionRefusedByResolverError` carrying the text the
person reads. The result lives no longer than the act that asked.
"""

from __future__ import annotations

from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError, ConnectorOutOfReachError
from tai42_contract.connectors.models import (
    CONNECTION_KIND,
    ConnectionCredential,
    ConnectionFacts,
    ConnectionRecord,
    ConnectionRefusal,
    ResolvedConnection,
)
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.ownership import RecordDisabledError

from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.connectors.providers.registry import (
    ConnectorEntry,
    ConnectorRefusal,
    ConnectorUse,
    get_connector,
    usable_connector,
)
from tai42_skeleton.connectors.runtime.refresh import ConnectorStateRefusedError, serve_record
from tai42_skeleton.connectors.shared_setting import missing_refusal, require_shared
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_as_stored, open_record
from tai42_skeleton.connectors.store.redis_pg import token_store


class SeveralConnectionsHeldError(ConnectionRefusedByResolverError):
    """The principal holds several connections of a ``many`` connector and none was named."""


#: A connector as the one a connection is resolved for may use it, or why they may not.
_Reached = ConnectorEntry | ConnectorRefusal

# -- The connector ----------------------------------------------------------


async def _connector_for(connector_id: str, principal: str | None, *, admitted: ConnectorUse | None = None) -> _Reached:
    """The connector as ``principal`` reaches it."""
    try:
        return await usable_connector(connector_id, principal, admitted=admitted)
    except (ConnectorOutOfReachError, RecordDisabledError) as exc:
        return exc


def _registered_connector(connector_id: str) -> _Reached:
    """The connector as a read with no principal has it: whatever the registry holds."""
    try:
        return get_connector(connector_id)
    except KeyError:
        return ConnectorOutOfReachError(connector_id)


# -- The candidates ---------------------------------------------------------


def _usable_by(facts: ConnectionFacts, principal: str) -> bool:
    """Whether the connection is ``principal``'s own or a shared one."""
    return facts.shared or facts.owner == principal


def _is_candidate(facts: ConnectionFacts) -> bool:
    """Whether it may be chosen: it holds a slot on a ``one`` connector, is not ``revoked`` on a ``many``."""
    return facts.state != "revoked" if facts.single is None else facts.single


def _not_yours(connection_id: str) -> ConnectionRefusedByResolverError:
    return ConnectionRefusedByResolverError(f"connection {connection_id} is not yours")


def _none_held(connector: _Reached) -> ConnectionRefusedByResolverError:
    if not isinstance(connector, ConnectorEntry):
        return ConnectionRefusedByResolverError(str(connector))
    return ConnectionRefusedByResolverError(
        f"you have no {connector.descriptor.noun.one} for {connector.display_name}: connect it"
    )


def _opened(row: StoredConnection) -> tuple[ConnectionRecord, StoredConnection]:
    return open_record(row), row


async def _load(connection_id: str) -> tuple[ConnectionRecord, StoredConnection] | None:
    """The record of ``connection_id`` as stored, ``None`` where none is stored; an unreadable one raises."""
    try:
        return await load_as_stored(connection_id)
    except ConnectionNotFoundError:
        return None


async def _candidate(
    connector_id: str, connector: _Reached, principal: str
) -> tuple[ConnectionRecord, StoredConnection] | None:
    """The one connection ``principal`` would be served, as stored, whatever its state; ``None`` where they have none.

    One store read. Their own goes before a shared one; several on a ``many`` connector are refused.
    """
    usable = await token_store().usable_connections(connector_id, principal)
    candidates = [row for row in usable if _is_candidate(row.facts)]
    if not candidates:
        return None
    if len(candidates) > 1 and isinstance(connector, ConnectorEntry) and connector.cardinality == "many":
        raise SeveralConnectionsHeldError(
            f"you hold {len(candidates)} {connector.descriptor.noun.many} for {connector.display_name}: "
            "name one in connection"
        )
    return _opened(min(candidates, key=lambda row: row.facts.shared))


async def _named_candidate(
    connector_id: str, principal: str, connection_id: str
) -> tuple[ConnectionRecord, StoredConnection]:
    """The connection the ``connection`` argument names, refused where it is none of ``principal``'s candidates."""
    loaded = await _load(connection_id)
    if loaded is None:
        raise _not_yours(connection_id)
    record = loaded[0]
    if record.connector_id != connector_id or not _usable_by(record, principal) or not _is_candidate(record):
        raise _not_yours(connection_id)
    return loaded


# -- Serving ----------------------------------------------------------------


def _state_refusal(named: str, record: ConnectionRecord, refused: ConnectorStateRefusedError) -> str:
    """The text of a connection, ``named`` as the person reads it, in the state it was ``refused`` for."""
    if refused.state == "error":
        return f"{named}: {refused.state_text}"
    if not record.shared:
        return f"{named} is {refused.state}: reconnect it"
    return f"{named} is {refused.state}" + (f": {refused.state_text}" if refused.state_text else "")


async def _hand_out(loaded: tuple[ConnectionRecord, StoredConnection], connector: _Reached) -> ResolvedConnection:
    """Serve the loaded record under the one state rule, or refuse it naming whose connection it is.

    A connection whose connector is out of reach or disabled is named by the words it was made under.
    """
    record = loaded[0]
    whose = "the shared" if record.shared else "your"
    if not isinstance(connector, ConnectorEntry):
        raise ConnectionRefusedByResolverError(
            f"{whose} {CONNECTION_KIND.noun.one} for {record.connector_display_name}: {connector}"
        )
    try:
        served = await serve_record(record.connection_id, loaded=loaded)
    except ConnectorStateRefusedError as exc:
        named = f"{whose} {connector.descriptor.noun.one} for {connector.display_name}"
        raise ConnectionRefusedByResolverError(_state_refusal(named, record, exc)) from exc
    if served is None:
        raise AssertionError("a record that may be refreshed is served or refused")
    return resolved_of(served)


def resolved_of(served: ConnectionRecord) -> ResolvedConnection:
    """The resolver's result for a record :func:`~tai42_skeleton.connectors.runtime.refresh.serve_record` served."""
    return ResolvedConnection(
        id=served.connection_id,
        connector_id=served.connector_id,
        connector_display_name=served.connector_display_name,
        way=served.way,
        kind=served.kind,
        owner=served.owner,
        shared=served.shared,
        account_identity=served.account_identity,
        details=dict(served.details),
        settings=dict(served.settings),
        enabled_sub_services=list(served.enabled_sub_services),
        granted_scopes=list(served.granted_scopes),
        scopes_wanted=list(served.scopes_wanted),
        grant=served.grant,
        state=served.state,
        state_text=served.state_text,
        vendor_revocation=served.vendor_revocation,
        single=served.single,
        created_at=served.created_at,
        credential_written_at=served.credential_written_at,
        expires_at=served.access_token_expires_at,
        credential=ConnectionCredential(access_token=served.access_token, fields=dict(served.config_values)),
    )


# -- The reads for a principal ----------------------------------------------


async def resolve_connection(
    connector_id: str, principal: str | None, connection: str | None = None, *, admitted: ConnectorUse | None = None
) -> ResolvedConnection:
    """``principal``'s connection of ``connector_id``, chosen and served, in one store read where nothing is refreshed.

    On a ``many`` connector ``connection`` names one of the candidates (``connection <id> is not
    yours`` otherwise); absent, the only candidate is chosen and several are refused. A ``one``
    connector does not read ``connection``. With no principal bound the call is refused. ``admitted``
    is the use of a connector the dispatch gate admitted for this call.
    """
    if principal is None:
        raise ConnectionRefusedByResolverError(
            "resolve_connection refuses to resolve a connection with no execution identity bound"
        )
    connector = await _connector_for(connector_id, principal, admitted=admitted)
    if connection is not None and isinstance(connector, ConnectorEntry) and connector.cardinality == "many":
        return await _hand_out(await _named_candidate(connector_id, principal, connection), connector)
    loaded = await _candidate(connector_id, connector, principal)
    if loaded is None:
        raise _none_held(connector)
    return await _hand_out(loaded, connector)


async def resolve_own_connection(connector_id: str, principal: str) -> ResolvedConnection:
    """``principal``'s own private connection of the ``one`` connector ``connector_id``, never the shared one.

    Served or refused as :func:`resolve_connection` serves theirs, whoever acts, in one store read
    where nothing is refreshed.
    """
    connector = await _connector_for(connector_id, principal)
    usable = await token_store().usable_connections(connector_id, principal)
    own = next((row for row in usable if _is_candidate(row.facts) and not row.facts.shared), None)
    if own is None:
        raise _none_held(connector)
    return await _hand_out(_opened(own), connector)


async def resolve_shared_connection(setting: str, connection_id: str) -> ResolvedConnection:
    """The connection ``setting`` names, which must be a shared one.

    Fails CLOSED on an identity-less door: refused before any lookup when no execution identity is
    bound.
    """
    if get_execution_identity() is None:
        raise ConnectionRefusedByResolverError(
            f"resolve_shared_connection refuses to inject the credential of the connection {setting} names with no "
            "execution identity bound: an identity-less door must never receive the operator's credential"
        )
    loaded = await _load(connection_id)
    if loaded is None:
        raise ConnectionRefusedByResolverError(missing_refusal(connection_id))
    record = loaded[0]
    require_shared(record)
    return await _hand_out(loaded, await _connector_for(record.connector_id, acting_principal()))


async def resolve_named_connection(connection_id: str, principal: str) -> ResolvedConnection:
    """The connection a listing act names, which must be ``principal``'s own or a shared one."""
    loaded = await _load(connection_id)
    if loaded is None or not _usable_by(loaded[0], principal):
        raise _not_yours(connection_id)
    return await _hand_out(loaded, await _connector_for(loaded[0].connector_id, principal))


async def _signin_candidate(
    connector_id: str, principal: str
) -> tuple[tuple[ConnectionRecord, StoredConnection] | None, _Reached]:
    """``principal``'s candidate of a sign-in connector, and the connector; none held out of its reach is refused."""
    connector = await _connector_for(connector_id, principal)
    loaded = await _candidate(connector_id, connector, principal)
    if loaded is None and not isinstance(connector, ConnectorEntry):
        raise _none_held(connector)
    return loaded, connector


async def resolve_signin_connection(connector_id: str, principal: str) -> ResolvedConnection | None:
    """``principal``'s sign-in connection of ``connector_id``, else the shared one; ``None`` for neither.

    The chain is one of existence: a connection that exists in a refusing state is refused naming it,
    never passed over, so a caller's fall-back is reached only where ``None`` is answered.
    """
    loaded, connector = await _signin_candidate(connector_id, principal)
    return None if loaded is None else await _hand_out(loaded, connector)


async def chosen_signin_record(connector_id: str, principal: str) -> ConnectionRecord | None:
    """The record :func:`resolve_signin_connection` would hand out, as stored: chosen, never served.

    Its state is not read, nothing is refreshed; ``None`` where the principal holds none and none is shared.
    """
    loaded, _ = await _signin_candidate(connector_id, principal)
    return None if loaded is None else loaded[0]


def signin_refusal(connector_id: str) -> ConnectionRefusedByResolverError:
    """The refusal of a sign-in whose order ran out: no connection held, none shared, no fall-back set."""
    return _none_held(_registered_connector(connector_id))


# -- The reads with no principal --------------------------------------------


async def _served_or_refused(
    loaded: tuple[ConnectionRecord, StoredConnection],
) -> ResolvedConnection | ConnectionRefusal:
    try:
        return await _hand_out(loaded, _registered_connector(loaded[0].connector_id))
    except ConnectionRefusedByResolverError as exc:
        return ConnectionRefusal(str(exc))


async def resolve_by_account(connector_id: str, account_identity: str) -> ResolvedConnection | ConnectionRefusal | None:
    """The connection of the ``many`` connector ``connector_id`` made for ``account_identity``, whoever owns it.

    Served or refused as any other; ``None`` where the account has none not ``revoked``. No principal is needed.
    """
    row = await token_store().account_connection(connector_id, account_identity)
    return None if row is None else await _served_or_refused(_opened(row))


async def resolve_by_id(connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
    """The connection ``connection_id`` names, whoever owns it, served or refused; ``None`` where none stands.

    No principal is needed.
    """
    loaded = await _load(connection_id)
    return None if loaded is None else await _served_or_refused(loaded)


async def list_connections(connector_id: str) -> list[ConnectionFacts]:
    """The non-secret facts of every connection of ``connector_id``, whoever owns it; no principal is needed."""
    return [row.facts for row in await token_store().live_connections(connector_id)]


__all__ = [
    "SeveralConnectionsHeldError",
    "chosen_signin_record",
    "list_connections",
    "resolve_by_account",
    "resolve_by_id",
    "resolve_connection",
    "resolve_named_connection",
    "resolve_own_connection",
    "resolve_shared_connection",
    "resolve_signin_connection",
    "resolved_of",
    "signin_refusal",
]
