"""Begin or re-begin a connection of exactly one of its connector's ways.

An ``oauth`` way starts the authorize flow; a ``form`` way validates its fields and stores the
connection at once. A reconnect re-runs the connection's own way, or re-makes the connection under
another of the connector's ways, keeping its id, owner and visibility.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import SecretStr
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorWay
from tai42_contract.connectors.service import StartConnectResult

from tai42_skeleton.connectors.oauth import state
from tai42_skeleton.connectors.providers.registry import not_installed_message
from tai42_skeleton.connectors.service import connection_service as _svc

from .disconnect import revoke_held_grant_returning_vendor_revocation
from .flow import _start_flow
from .listing import list_the_acts_entries
from .persist import _persist, private_slot_conflict, slot_of
from .validation import _validate_return_url, _validate_sub_services, resolve_way, validate_fields


def installed_connector(connector_id: str) -> InstalledConnector:
    """The installed connector ``connector_id`` names; one no installed item ships is a ``ValueError`` (400)."""
    try:
        return _svc.get_connector(connector_id)
    except KeyError as exc:
        raise ValueError(not_installed_message(connector_id)) from exc


async def _refuse_a_second_private(entry: InstalledConnector, owner: str) -> None:
    """Refuse a ``one`` connector's second private connection of ``owner`` before any flow starts.

    Refused while a private connection of theirs that a read serves stands, whichever record holds
    the slot; a lapsed one alone refuses nothing (the connect's write purges it). The read is the
    connector's live rows of ``owner`` from the store's slot columns, nothing decrypted. The store's
    slot index is the durable arbiter at the write; this answers the person before a sign-in they
    could not complete.
    """
    if entry.cardinality != "one":
        return
    rows = await _svc.token_store().usable_connections(entry.connector.id, owner)
    if any(row.visibility == "private" for row in rows):
        raise private_slot_conflict(entry.connector.id)


async def _refuse_a_regrant_beside_the_private_one(record: ConnectionRecord) -> None:
    """Refuse a new grant — a reconnect, a consent toggle — on a record whose slot its owner's other live record holds.

    A replaced record written beside its owner's private one holds no slot; the write that completes
    its reconnect or consent toggle claims it, and meets the private ``409`` while a live record
    holds it. A lapsed holder is free: that write purges it. This answers before any flow starts;
    the store's slot index is the durable arbiter at the write.
    """
    slot = slot_of(record)
    if not slot.single:
        return
    holder = await _svc.token_store().slot_holder(slot)
    if holder is not None and holder.connection_id != record.connection_id and not holder.lapsed:
        raise private_slot_conflict(record.connector_id)


async def start_connect(
    *,
    owner: str,
    connector_id: str,
    way: str | None,
    fields: dict[str, str],
    return_url: str | None,
    origin: str,
    ask: str | None = None,
) -> StartConnectResult | ConnectionRecord:
    """Begin a connect of ``owner``'s connection under exactly one of the connector's ways.

    An ``oauth`` way persists its flow state, ``ask`` among it for its completion to answer, and
    returns the authorize URL; a ``form`` way
    validates its fields whole, stores the connection, lists its entries with it
    (:func:`list_the_acts_entries`) and returns the record. Every sub-service
    of the connector is enabled. The Origin is validated only on the ``oauth`` branch, inside
    ``_start_flow`` before it signs the redirect state — a form way has no redirect flow.
    """
    entry = installed_connector(connector_id)
    descriptor = entry.connector
    chosen = resolve_way(descriptor, way)
    validate_fields(chosen, fields)
    landing = _validate_return_url(return_url)
    enabled = sorted(descriptor.sub_services)
    _validate_sub_services(descriptor, enabled)
    await _refuse_a_second_private(entry, owner)

    if chosen.credential.kind == "form":
        record = ConnectionRecord(
            owner=owner,
            connection_id=str(uuid.uuid4()),
            connector_id=descriptor.id,
            way=chosen.id,
            kind="form",
            enabled_sub_services=enabled,
            config_values={key: SecretStr(value) for key, value in fields.items()},
            created_at=datetime.now(UTC),
        )
        await _persist(record, create_only=True)
        await list_the_acts_entries(record, entry.item)
        return record

    return await _start_flow(
        descriptor=descriptor,
        way=chosen,
        owner=owner,
        enabled_sub_services=enabled,
        return_url=landing,
        origin=origin,
        operation=state.FlowOperation.CONNECT,
        reconnect_connection_id=None,
        ask=ask,
    )


async def start_reconnect(
    *,
    connection_id: str,
    way: str | None,
    fields: dict[str, str],
    return_url: str | None,
    origin: str,
    ask: str | None = None,
) -> StartConnectResult | ConnectionRecord:
    """Re-run the connection's recorded way, or re-make it under the way ``way`` names.

    A ``form`` way's values are replaced at once and its entries listed with it (the record is the
    answer); an ``oauth`` way's
    grant is re-run through the authorize flow, which
    :func:`~tai42_skeleton.connectors.service.connection_service.complete.complete_connect`
    finishes on the same record. A grant the record holds under the ``oauth`` way it leaves is
    revoked at the vendor before the record is rewritten, its answer the record's
    ``vendor_revocation``; the re-make goes on whatever the answer. The record's id, owner and
    visibility are kept, and its write claims its connector's slot. An ``oauth`` way carries ``ask``
    to its completion.
    """
    record = await _svc.load_record(connection_id)
    entry = installed_connector(record.connector_id)
    descriptor = entry.connector
    chosen = resolve_way(descriptor, way if way is not None else record.way)
    validate_fields(chosen, fields)
    landing = _validate_return_url(return_url)
    _validate_sub_services(descriptor, record.enabled_sub_services)
    await _refuse_a_regrant_beside_the_private_one(record)

    if chosen.credential.kind == "form":
        remade = await _remake_under_form(connection_id, chosen, fields)
        await list_the_acts_entries(remade, entry.item)
        return remade

    return await _start_flow(
        descriptor=descriptor,
        way=chosen,
        owner=record.owner,
        enabled_sub_services=record.enabled_sub_services,
        return_url=landing,
        origin=origin,
        operation=state.FlowOperation.RECONNECT,
        reconnect_connection_id=connection_id,
        record=record if record.kind == "oauth" else None,
        ask=ask,
    )


async def _remake_under_form(connection_id: str, way: ConnectorWay, fields: dict[str, str]) -> ConnectionRecord:
    """Replace the record's values with ``way``'s, under the connection lock; a left grant is revoked first."""
    async with _svc.connection_lock(connection_id):
        record, started_blob = await _svc.load_record_with_blob(connection_id)
        vendor_revocation = await revoke_held_grant_returning_vendor_revocation(record)
        remade = record.rewritten(
            {
                "way": way.id,
                "kind": "form",
                "config_values": {key: SecretStr(value) for key, value in fields.items()},
                "account_identity": None,
                "access_token": None,
                "refresh_token": None,
                "access_token_expires_at": None,
                "granted_scopes": [],
                "grant": None,
                "scopes_wanted": [],
                "state": "connected",
                "state_text": None,
                "vendor_revocation": vendor_revocation,
            }
        )
        await _persist(remade, expected_blob=started_blob, slot=slot_of(remade))
        await _svc.clear_refresh_cooldown(connection_id)
    return remade
