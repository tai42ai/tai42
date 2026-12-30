"""Begin or re-begin a connection of exactly one of its connector's ways.

An ``oauth`` way starts the authorize flow and an ``external`` way the flow of its page; a ``form``
or ``none`` way stores the connection at once. A reconnect re-runs the connection's own way, or
re-makes the connection under another of the connector's ways, keeping its id, owner and visibility.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionFacts, ConnectionRecord
from tai42_contract.connectors.providers import ConnectorWay
from tai42_contract.connectors.service import FlowOperation, StartConnectResult
from tai42_contract.connectors.steps import Account
from tai42_contract.connectors.store import ConnectionSlot, slot_of

from tai42_skeleton.connectors.connection_steps import connection_steps
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, usable_connector
from tai42_skeleton.connectors.service import connection_service as _svc

from .flow import Flow, start_external_flow, start_oauth_flow
from .listing import list_the_acts_entries
from .making import Credential, asked_of_step, make_record, remake
from .persist import (
    beside_the_private_one_text,
    persist_claiming_its_slot,
    refuse_a_held_slot,
    second_connection_text,
)
from .validation import _validate_return_url, _validate_sub_services, resolve_way, validate_fields


async def refuse_a_regrant_beside_the_private_one(entry: ConnectorEntry, facts: ConnectionFacts) -> None:
    """Refuse a new credential — a reconnect, a consent toggle — on a record whose slot another connection holds.

    A record written beside its owner's private one holds no slot; the write that completes its
    reconnect or consent claims it, and is refused while another holds it.
    """
    if entry.cardinality == "one":
        await refuse_a_held_slot(
            slot_of(facts),
            beside_the_private_one_text(entry.descriptor.noun.one, entry.display_name),
            claimant=facts.connection_id,
        )


async def start_connect(
    *,
    owner: str,
    connector_id: str,
    way: str,
    fields: dict[str, str],
    return_url: str | None,
    origin: str,
    ask: str | None = None,
) -> StartConnectResult | ConnectionRecord:
    """Begin a connect of ``owner``'s connection under the way ``way`` of a connector they may use.

    The way's fields are validated whole and every sub-service of the connector is enabled. A
    ``form`` or ``none`` way stores the connection, lists its entries with it
    (:func:`list_the_acts_entries`) and returns the record; an ``oauth`` or ``external`` way
    persists its flow state, ``ask`` among it for its completion to answer, and returns the URL the
    person opens. The Origin is validated only there, before the flow's state is signed: the other
    ways have no redirect.
    """
    entry = await usable_connector(connector_id, owner)
    descriptor = entry.descriptor
    chosen = resolve_way(descriptor, way)
    values = _secret(validate_fields(chosen, fields))
    landing = _validate_return_url(return_url)
    enabled = sorted(descriptor.sub_services)
    _validate_sub_services(descriptor, enabled)
    refusal = second_connection_text(descriptor.noun.one, entry.display_name)
    if entry.cardinality == "one":
        await refuse_a_held_slot(ConnectionSlot(connector_id=descriptor.id, owner=owner, visibility="private"), refusal)

    if chosen.credential.kind in ("form", "none"):
        credential = await _credential_of_fields(entry, chosen, values)
        record = await make_record(entry, credential, owner=owner, enabled_sub_services=enabled)
        await persist_claiming_its_slot(record, refusal)
        await list_the_acts_entries(record, entry)
        return record

    flow = Flow(
        entry=entry,
        way=chosen,
        owner=owner,
        turned_on=enabled,
        return_url=landing,
        origin=origin,
        operation=FlowOperation.CONNECT,
        ask=ask,
    )
    if chosen.credential.kind == "external":
        return await start_external_flow(flow, values)
    return await start_oauth_flow(flow)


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

    A ``form`` or ``none`` way re-makes the connection at once
    (:func:`~tai42_skeleton.connectors.service.connection_service.making.remake`) and lists its
    entries with it; an ``oauth`` or ``external`` way starts a flow, carrying ``ask``, which
    :func:`~tai42_skeleton.connectors.service.connection_service.complete.complete_connect`
    finishes on the same record. An ``external`` way given no field runs on the record's own values.
    """
    record = await _svc.load_record(connection_id)
    entry = await usable_connector(record.connector_id, record.owner)
    descriptor = entry.descriptor
    chosen = resolve_way(descriptor, record.way if way is None else way)
    values = _secret(validate_fields(chosen, fields or _kept_values(record, chosen)))
    landing = _validate_return_url(return_url)
    _validate_sub_services(descriptor, record.enabled_sub_services)
    await refuse_a_regrant_beside_the_private_one(entry, record)

    if chosen.credential.kind in ("form", "none"):
        remade = await remake(entry, connection_id, await _credential_of_fields(entry, chosen, values))
        await list_the_acts_entries(remade, entry)
        return remade

    flow = Flow(
        entry=entry,
        way=chosen,
        owner=record.owner,
        turned_on=[],
        return_url=landing,
        origin=origin,
        operation=FlowOperation.RECONNECT,
        record=record,
        ask=ask,
    )
    if chosen.credential.kind == "external":
        return await start_external_flow(flow, values)
    return await start_oauth_flow(flow)


def _secret(values: Mapping[str, str]) -> dict[str, SecretStr]:
    return {key: SecretStr(value) for key, value in values.items()}


def _kept_values(record: ConnectionRecord, way: ConnectorWay) -> dict[str, str]:
    """The values ``record`` holds of the fields of its own ``external`` way ``way``; none of another way's."""
    if way.credential.kind != "external" or record.way != way.id:
        return {}
    held = record.config_values
    return {field.key: held[field.key].get_secret_value() for field in way.credential.fields if field.key in held}


async def _credential_of_fields(
    entry: ConnectorEntry, way: ConnectorWay, values: Mapping[str, SecretStr]
) -> Credential:
    """The credential of a ``form`` or ``none`` way, once the connector's ``verify`` step accepts a form's values."""
    verify = connection_steps(entry.descriptor.id).verify
    account = None
    if way.credential.kind == "form" and verify is not None:
        account = await asked_of_step(entry.display_name, verify(way.id, values))
    return Credential(way=way.id, kind=way.credential.kind, account=account or Account(), config_values=values)
