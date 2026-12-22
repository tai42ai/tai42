"""The resolver — the one place a connection is chosen and handed out, at the moment of use.

``resolve_connection`` chooses a principal's connection of a connector (a ``one`` connector: the
principal's own private one, else the deployment's shared one; a ``many`` connector: the one the
``connection`` argument names among the principal's own and the shared ones, else the only one).
``resolve_shared_connection`` resolves the connection a setting names, which must be shared.
``resolve_named_connection`` resolves the connection a listing act names, which must be the principal's
own or shared. Each refuses a connector no installed item ships, then applies the one state rule
(:func:`~tai42_skeleton.connectors.runtime.refresh.serve_record`: ``connected`` used, ``expired``
refreshed and used or refused, ``revoked`` and ``error`` refused), its refusal naming whose
connection it is. Every refusal is a
:class:`~tai42_contract.connectors.errors.ConnectionRefusedByResolverError` carrying the text the
person reads. The result lives no longer than the act that asked.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionCredential, ConnectionRecord, ResolvedConnection
from tai42_contract.connectors.store import LiveConnection

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.connectors.providers.registry import get_connector, not_installed_message
from tai42_skeleton.connectors.runtime.refresh import ConnectorStateRefusedError, serve_record
from tai42_skeleton.connectors.shared_setting import require_shared
from tai42_skeleton.connectors.store import token_store
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_record_with_blob, open_record

logger = logging.getLogger(__name__)


def _installed(connector_id: str) -> InstalledConnector:
    try:
        return get_connector(connector_id)
    except KeyError as exc:
        raise ConnectionRefusedByResolverError(not_installed_message(connector_id)) from exc


def _none_held(connector_id: str, principal: str) -> ConnectionRefusedByResolverError:
    return ConnectionRefusedByResolverError(
        f"no connection for {connector_id}: {principal} has none and the deployment shares none"
    )


def _not_yours(connection_id: str) -> ConnectionRefusedByResolverError:
    return ConnectionRefusedByResolverError(f"connection {connection_id} is not yours")


def _usable_by(record: ConnectionRecord, principal: str) -> bool:
    """Whether ``principal`` may use ``record``: its own private connection, or a shared one."""
    return record.shared or record.owner == principal


def _opened(row: LiveConnection, connector_id: str, principal: str) -> ConnectionRecord:
    """The sealed record of a row the slot columns chose, held to the connector asked and its own owner and visibility.

    The columns are plain text a restore writes beside the sealed record; a row whose columns
    disagree with its record is refused, and the record decides whose it is.
    """
    record = open_record(row.connection_id, row.blob)
    if (record.connector_id, record.owner, record.visibility) != (connector_id, row.owner, row.visibility):
        logger.error(
            "connectors: connection %s: its stored slot (%s, %s, %s) disagrees with its sealed record (%s, %s, %s)",
            row.connection_id,
            connector_id,
            row.owner,
            row.visibility,
            record.connector_id,
            record.owner,
            record.visibility,
        )
        raise ConnectionRefusedByResolverError(
            f"connection {row.connection_id}: its stored slot disagrees with its sealed record; refused"
        )
    if not _usable_by(record, principal):
        raise _not_yours(row.connection_id)
    return record


def _own_refusal(record: ConnectionRecord, state: str) -> str:
    return f"your connection for {record.connector_id} is {state}: reconnect it"


def _shared_refusal(record: ConnectionRecord, state: str) -> str:
    return (
        f"the deployment's shared connection for {record.connector_id} is {state}: an administrator must reconnect it"
    )


def _named_refusal(record: ConnectionRecord, state: str) -> str:
    return f"connection {record.connection_id} is {state}: its owner must reconnect it"


def _whose(record: ConnectionRecord) -> Callable[[ConnectionRecord, str], str]:
    return _shared_refusal if record.shared else _own_refusal


async def _hand_out(
    loaded: tuple[ConnectionRecord, bytes], refusal: Callable[[ConnectionRecord, str], str]
) -> ResolvedConnection:
    """Apply the one state rule to the loaded record and build the result, refusing a refusing state by ``refusal``."""
    record = loaded[0]
    try:
        served = await serve_record(record.connection_id, loaded=loaded)
    except ConnectorStateRefusedError as exc:
        raise ConnectionRefusedByResolverError(refusal(record, exc.state)) from exc
    assert served is not None  # noqa: S101 serve_record answers a record whenever it may refresh
    return resolved_of(served)


def resolved_of(served: ConnectionRecord) -> ResolvedConnection:
    """The resolver's result for a record :func:`~tai42_skeleton.connectors.runtime.refresh.serve_record` served."""
    return ResolvedConnection(
        id=served.connection_id,
        connector_id=served.connector_id,
        shared=served.shared,
        way=served.way,
        enabled_sub_services=list(served.enabled_sub_services),
        expires_at=served.access_token_expires_at,
        credential=ConnectionCredential(access_token=served.access_token, fields=dict(served.config_values)),
    )


async def _load(connection_id: str) -> tuple[ConnectionRecord, bytes] | None:
    """The record of ``connection_id`` with its ciphertext, ``None`` where none is stored; an unreadable one raises."""
    try:
        return await load_record_with_blob(connection_id)
    except ConnectionNotFoundError:
        return None


async def resolve_connection(
    connector_id: str, principal: str | None, connection: str | None = None
) -> ResolvedConnection:
    """``principal``'s connection of ``connector_id``, chosen and handed out under the one state rule.

    Chosen as :func:`_choose_connection` chooses it.
    """
    loaded = await _choose_connection(connector_id, principal, connection)
    return await _hand_out(loaded, _whose(loaded[0]))


async def _choose_connection(
    connector_id: str, principal: str | None, connection: str | None = None
) -> tuple[ConnectionRecord, bytes]:
    """The record of ``principal``'s connection of ``connector_id`` and its ciphertext, as stored, whatever its state.

    One store read per use: a ``one`` connector (``connection`` not read) reads the connector's
    connections the principal may use, and the principal's own private one decides where one
    exists, whatever its state (the one holding the connector's slot, where a replaced record stands
    beside it); only a principal with none takes the deployment's shared one. A
    ``many`` connector: ``connection`` names one of the principal's own or the shared ones, read
    by its id (``connection <id> is not yours`` otherwise); absent, the usable ones are read and
    exactly one is chosen, several refused naming them. With no principal bound the call is refused.
    """
    if principal is None:
        raise ConnectionRefusedByResolverError(
            "resolve_connection refuses to resolve a connection with no execution identity bound"
        )
    entry = _installed(connector_id)
    if entry.cardinality == "many" and connection is not None:
        loaded = await _load(connection)
        if loaded is None or loaded[0].connector_id != connector_id or not _usable_by(loaded[0], principal):
            raise _not_yours(connection)
        return loaded
    loaded = await _usable_chosen(entry, principal)
    if loaded is None:
        raise _none_held(connector_id, principal)
    return loaded


async def _usable_chosen(entry: InstalledConnector, principal: str) -> tuple[ConnectionRecord, bytes] | None:
    """The record the one-or-many rule chooses among ``principal``'s usable connections, and its ciphertext.

    One store read; ``None`` where the principal holds none and none is shared.
    """
    usable = await token_store().usable_connections(entry.connector.id, principal)
    if not usable:
        return None
    return _chosen_of(usable, entry, principal)


def _chosen_of(
    usable: list[LiveConnection], entry: InstalledConnector, principal: str
) -> tuple[ConnectionRecord, bytes]:
    """The record the one-or-many rule chooses among ``usable``, which is not empty, and its ciphertext."""
    connector_id = entry.connector.id
    if entry.cardinality == "one":
        own = [row for row in usable if row.visibility == "private"]
        # A replaced record beside the principal's private one holds no slot and decides nothing.
        holding = [row for row in own if row.single]
        chosen = next(iter(holding or own or usable))
        return _opened(chosen, connector_id, principal), chosen.blob
    if len(usable) > 1:
        records = [_opened(row, connector_id, principal) for row in usable]
        named = ", ".join(
            f"{record.connection_id} ({record.account_identity})" if record.account_identity else record.connection_id
            for record in records
        )
        raise ConnectionRefusedByResolverError(
            f"connector {connector_id}: {principal} holds {len(usable)} connections; name one in connection: {named}"
        )
    (only,) = usable
    return _opened(only, connector_id, principal), only.blob


async def resolve_shared_connection(setting: str, connection_id: str) -> ResolvedConnection:
    """The connection ``setting`` names, which must be the deployment's shared one.

    Fails CLOSED on an identity-less door: refused before any lookup when no execution identity is
    bound. A connection id that names no connection is refused with the no-connection text for the
    acting principal.
    """
    if get_execution_identity() is None:
        raise ConnectionRefusedByResolverError(
            "resolve_shared_connection refuses to inject a connection credential with no execution "
            "identity bound: an identity-less door must never receive the operator's credential"
        )
    loaded = await _load(connection_id)
    if loaded is None:
        raise _none_held(connection_id, acting_principal() or "the platform")
    record = loaded[0]
    _installed(record.connector_id)
    require_shared(setting, record)
    return await _hand_out(loaded, _shared_refusal)


async def resolve_named_connection(connection_id: str, principal: str) -> ResolvedConnection:
    """The connection a listing act names, which must be ``principal``'s own or the deployment's shared one."""
    loaded = await _load(connection_id)
    if loaded is None or not _usable_by(loaded[0], principal):
        raise _not_yours(connection_id)
    _installed(loaded[0].connector_id)
    return await _hand_out(loaded, _named_refusal)


async def resolve_signin_connection(connector_id: str, principal: str) -> ResolvedConnection | None:
    """``principal``'s sign-in connection of ``connector_id``, else the deployment's shared one; ``None`` for neither.

    The chain is one of existence: a connection that exists in a refusing state is refused naming it,
    never passed over, so a caller's fall-back is reached only where ``None`` is answered.
    """
    loaded = await _usable_chosen(_installed(connector_id), principal)
    if loaded is None:
        return None
    return await _hand_out(loaded, _whose(loaded[0]))


async def chosen_signin_record(connector_id: str, principal: str) -> ConnectionRecord | None:
    """The record :func:`resolve_signin_connection` would hand out, as stored: chosen, never served.

    Its state is not read, nothing is refreshed; ``None`` where the principal holds none and none is shared.
    """
    loaded = await _usable_chosen(_installed(connector_id), principal)
    return None if loaded is None else loaded[0]


def signin_refusal(connector_id: str, principal: str) -> ConnectionRefusedByResolverError:
    """The refusal of a sign-in whose order ran out: no connection held, none shared, no fall-back set."""
    return _none_held(connector_id, principal)


__all__ = [
    "chosen_signin_record",
    "resolve_connection",
    "resolve_named_connection",
    "resolve_shared_connection",
    "resolve_signin_connection",
    "resolved_of",
    "signin_refusal",
]
