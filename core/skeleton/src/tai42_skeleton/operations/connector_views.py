"""The views of connectors the ``/api/connectors`` routes answer: what a connector is, and what it is to the caller.

A view never carries a client's secret. A list makes each of its reads once, whatever the number of connectors.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.models import AutomaticClient
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay
from tai42_contract.connectors.types import (
    ConnectorType,
    CustomConnectorRecord,
    NoCredential,
    OAuthCredential,
    connector_types,
    lines_for_owner,
)
from tai42_contract.ownership import OwnershipAct
from tai42_kit.db import component_store_configured

from tai42_skeleton.access_control.management import principal_display_names
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.command_server.offer import command_server_refusal
from tai42_skeleton.connectors.connection_steps import connection_steps
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.custom.record import names_held
from tai42_skeleton.connectors.custom.store import (
    custom_connectors_ownership,
    list_custom_connectors,
    read_custom_connector,
)
from tai42_skeleton.connectors.custom.validation import declared_type
from tai42_skeleton.connectors.managed_listing import MountedServer, mounted_servers_of, mounted_title
from tai42_skeleton.connectors.oauth.client_document import automatic_client, automatic_client_at
from tai42_skeleton.connectors.oauth.redirect import callback_uris
from tai42_skeleton.connectors.providers.registry import (
    ConnectorEntry,
    CustomSource,
    MarketplaceSource,
    connectable_connectors,
    connector_refusals,
    connectors_in_reach,
    get_connector,
)
from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server
from tai42_skeleton.connectors.service.connection_service.validation import offered_ways
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.catalog_store import fetch_categories
from tai42_skeleton.connectors.store.listing_store import read_connector_listings
from tai42_skeleton.connectors.store.mounted_settings_store import read_mounted_settings
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.operations._authority import resolve_caller
from tai42_skeleton.operations.connector_store_gate import connector_store_refusals
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.response_models.connectors import (
    ClientCredentials,
    ConnectableConnectorView,
    ConnectableSourceView,
    ConnectableSubServiceView,
    ConnectorDetailView,
    ConnectorsView,
    ConnectorToolView,
    ConnectorTypeView,
    ConnectorView,
    ConnectorWayView,
    CustomConnectorDetailView,
    CustomSourceView,
    FormCredentialView,
    MarketplaceSourceView,
    NoCredentialView,
    OAuthCredentialView,
    SignInClientView,
    SubServiceLaunchView,
    SubServiceView,
    WayFieldView,
)
from tai42_skeleton.ownership import acting_owns, records_permitting_principal
from tai42_skeleton.variables.store import read_variables


@dataclass(frozen=True)
class _Told:
    """What the views of one answer are told from.

    ``records`` are the custom connectors' by id, ``names`` the principals' display names, ``with_client`` the ids of
    the connectors whose sign-in client is stored, ``held`` each counted connector's connections by owner, ``servers``
    the mounted servers by title.
    """

    principal: str | None
    is_admin: bool
    records: Mapping[str, CustomConnectorRecord]
    names: Mapping[str, str]
    with_client: Collection[str]
    held: Mapping[str, Mapping[str, int]]
    servers: Mapping[str, MountedServer]

    def name_of(self, principal: str) -> str:
        """``principal``'s display name; one with no row goes by its id."""
        return self.names.get(principal, principal)


def _record_of(entry: ConnectorEntry, records: Mapping[str, CustomConnectorRecord]) -> CustomConnectorRecord | None:
    return records[entry.descriptor.id] if isinstance(entry.source, CustomSource) else None


async def _told(
    entries: Collection[ConnectorEntry],
    records: Mapping[str, CustomConnectorRecord],
    servers: Mapping[str, MountedServer],
) -> _Told:
    is_admin = (await resolve_caller()).is_admin
    signing_in: list[str] = []
    counted: list[str] = []
    for entry in entries:
        record = _record_of(entry, records)
        if entry.descriptor.oauth_way is not None:
            signing_in.append(entry.descriptor.id)
        if is_admin if record is None else acting_owns(record):
            counted.append(entry.descriptor.id)
    stored = component_store_configured(SKELETON_COMPONENT)
    sources = await client_store.active_client_store().sources(signing_in) if stored and signing_in else {}
    return _Told(
        principal=acting_principal(),
        is_admin=is_admin,
        records=records,
        names=await principal_display_names() if any(isinstance(each.source, CustomSource) for each in entries) else {},
        with_client={connector_id for connector_id, source in sources.items() if source == "manual"},
        held=await RedisPgConnectorTokenStore().standing_counts(counted) if stored and counted else {},
        servers=servers,
    )


# -- the parts of a view ----------------------------------------------------------------------------


def _sign_in(way: ConnectorWay, record: CustomConnectorRecord | None) -> tuple[str | None, AutomaticClient | None]:
    """The sign-in service of ``way`` and the client a sign-in gets with none stored, as far as they are known."""
    if record is not None and isinstance(record.credential, OAuthCredential):
        return record.credential.issuer, automatic_client_at(record.credential)
    declared = way.credential.oauth
    if declared is None or declared.issuer is None:
        return None, None
    return declared.issuer, automatic_client(registration_published=False, client_document_accepted=False)


def _way_view(way: ConnectorWay, record: CustomConnectorRecord | None) -> ConnectorWayView:
    issuer, client = _sign_in(way, record)
    return ConnectorWayView(
        id=way.id,
        label=way.label,
        kind=way.credential.kind,
        fields=[
            WayFieldView(
                key=field.key,
                name=field.name or field.key,
                label=field.label,
                secret=field.secret,
                required=field.required,
                prefix=field.prefix,
            )
            for field in way.credential.fields
        ],
        issuer=issuer,
        automatic_client=client,
    )


def _facts(entry: ConnectorEntry, told: _Told) -> dict[str, Any]:
    """The fields every view of ``entry`` holds."""
    descriptor = entry.descriptor
    credentials: ClientCredentials | None = None
    if descriptor.oauth_way is not None:
        credentials = "set" if descriptor.id in told.with_client else "not set"
    record = _record_of(entry, told.records)
    return {
        "id": descriptor.id,
        "name": entry.name,
        "display_name": entry.display_name,
        "description": entry.description,
        "icon_url": entry.icon_url,
        "category": descriptor.category,
        "cardinality": entry.cardinality,
        "noun": descriptor.noun,
        "ways": [_way_view(way, record) for way in offered_ways(descriptor)],
        "client_credentials": credentials,
    }


def _sub_services(descriptor: ConnectorDescriptor) -> list[ConnectableSubServiceView]:
    return [
        ConnectableSubServiceView(
            id=each.id,
            title=mounted_title(descriptor, each.id),
            display_name=each.display_name,
            description=each.description,
            scopes=each.scopes,
        )
        for each in descriptor.sub_services.values()
    ]


def _launch(descriptor: ConnectorDescriptor, sub_service: str) -> SubServiceLaunchView:
    server = resolve_mcp_server(descriptor, sub_service)
    return SubServiceLaunchView(type=server.type, url=server.url)


def _source_view(
    source: MarketplaceSource | CustomSource, record: CustomConnectorRecord | None, told: _Told
) -> MarketplaceSourceView | CustomSourceView:
    if isinstance(source, MarketplaceSource):
        return MarketplaceSourceView(item=source.item, plugin=source.plugin)
    assert record is not None  # noqa: S101 a custom connector's record is read with it
    return CustomSourceView(
        type=record.type,
        owner=record.owner,
        owner_display_name=told.name_of(record.owner),
        visibility=record.visibility,
        shared_with=record.shared_with,
        enabled=record.enabled,
        mine=acting_owns(record),
        sandbox_profile=record.sandbox_profile,
        runs_as=record.runs_as,
        session_ttl_seconds=record.session_ttl_seconds,
    )


def _others_connected(entry: ConnectorEntry, record: CustomConnectorRecord | None, told: _Told) -> int | None:
    if not (told.is_admin if record is None else acting_owns(record)):
        return None
    held = told.held.get(entry.descriptor.id, {})
    return sum(count for owner, count in held.items() if owner != told.principal)


def _view(entry: ConnectorEntry, told: _Told) -> ConnectorView:
    descriptor, record = entry.descriptor, _record_of(entry, told.records)
    exclude_tools = None
    if record is not None and acting_owns(record):
        servers = [told.servers.get(mounted_title(descriptor, each)) for each in descriptor.sub_services]
        exclude_tools = [tool for server in servers if server is not None for tool in server.settings.exclude]
    connection_settings = connection_steps(descriptor.id).connection_settings
    return ConnectorView(
        **_facts(entry, told),
        source=_source_view(entry.source, record, told),
        sub_services=[
            SubServiceView(**each.model_dump(), launch=_launch(descriptor, each.id))
            for each in _sub_services(descriptor)
        ],
        details_labels=descriptor.details_labels,
        connection_settings_schema=None if connection_settings is None else connection_settings.model_json_schema(),
        exclude_tools=exclude_tools,
        others_connected=_others_connected(entry, record, told),
    )


def _connectable_view(entry: ConnectorEntry, told: _Told) -> ConnectableConnectorView:
    record = told.records[entry.descriptor.id]
    connector_type = declared_type(record.name, record.type)
    owner = told.name_of(record.owner)
    return ConnectableConnectorView(
        **_facts(entry, told),
        source=ConnectableSourceView(owner_display_name=owner),
        sub_services=_sub_services(entry.descriptor),
        lines=lines_for_owner(connector_type.lines, owner),
        listing=connector_type.listing,
    )


# -- the list ---------------------------------------------------------------------------------------


async def _type_views() -> list[ConnectorTypeView]:
    types = connector_types()
    refusal = await command_server_refusal() if any(each.launch == "sandbox" for each in types) else None
    return [
        ConnectorTypeView(
            **each.model_dump(exclude={"compile"}), unavailable_reason=refusal if each.launch == "sandbox" else None
        )
        for each in types
    ]


async def connectors_view() -> ConnectorsView:
    """Every connector the caller reaches or may connect, with the categories, the types and the callback addresses."""
    principal = acting_principal()
    records = {record.connector_id: record for record in await list_custom_connectors()}
    in_reach = await connectors_in_reach(principal, records=list(records.items()))
    connectable = await connectable_connectors(principal, records.keys() - in_reach.keys())
    told = await _told([*in_reach.values(), *connectable.values()], records, instance.app._mounted_servers)
    views = [
        *(_view(entry, told) for entry in in_reach.values()),
        *(_connectable_view(entry, told) for entry in connectable.values()),
    ]
    return ConnectorsView(
        connectors=sorted(views, key=lambda view: (view.display_name.casefold(), view.id)),
        categories=await fetch_categories() if component_store_configured(SKELETON_COMPONENT) else [],
        types=await _type_views(),
        redirect_uris=callback_uris(),
    )


# -- one connector ----------------------------------------------------------------------------------


async def _servers_of(entry: ConnectorEntry) -> dict[str, MountedServer]:
    """``entry``'s mounted servers by title, as the store holds their settings and their listings now."""
    if not component_store_configured(SKELETON_COMPONENT):
        return mounted_servers_of(entry, {}, {})
    connector_id = entry.descriptor.id
    settings = await read_mounted_settings(connector_id)
    listings = await read_connector_listings(connector_id)
    return mounted_servers_of(
        entry,
        {(row.connector_id, row.sub_service): row for row in settings},
        {(kept.connector_id, kept.title): kept for kept in listings},
    )


async def record_connector_view(record: CustomConnectorRecord) -> ConnectorView:
    """The view of the custom connector ``record``, in its caller's reach."""
    entry = custom_connector_entry(record)
    return _view(entry, await _told([entry], {record.connector_id: record}, await _servers_of(entry)))


async def one_connector_view(
    connector_id: str,
) -> ConnectorDetailView | CustomConnectorDetailView | ConnectableConnectorView:
    """The view of ``connector_id`` with its tools, or what connecting it takes where it is connectable alone.

    One neither in the caller's reach nor connectable for them is refused: a ``404``, a ``409`` where it is disabled.
    """
    principal = acting_principal()
    try:
        entry = get_connector(connector_id)
    except KeyError as exc:
        raise NotFoundError(str(ConnectorOutOfReachError(connector_id))) from exc
    record = await read_custom_connector(connector_id) if isinstance(entry.source, CustomSource) else None
    records = {} if record is None else {connector_id: record}
    if connector_id in await connectors_in_reach(principal, records=list(records.items())):
        if record is not None:
            entry = custom_connector_entry(record)
        return await _detail(entry, record)
    if record is not None and await connectable_connectors(principal, [connector_id]):
        return _connectable_view(entry, await _told([entry], records, {}))
    refusal = (await connector_refusals([connector_id], principal, OwnershipAct.READ))[connector_id]
    if isinstance(refusal, ConnectorOutOfReachError):
        raise NotFoundError(str(refusal)) from refusal
    raise refusal


async def _detail(entry: ConnectorEntry, record: CustomConnectorRecord | None) -> ConnectorDetailView:
    servers = await _servers_of(entry)
    told = await _told([entry], {} if record is None else {record.connector_id: record}, servers)
    view = ConnectorDetailView(**dict(_view(entry, told)), tools=_tools(entry.descriptor, servers))
    if record is None:
        return view
    connector_type = declared_type(record.name, record.type)
    return CustomConnectorDetailView(
        **dict(view),
        definition=await _definition(record, connector_type, told),
        credential=await _credential(record),
        lines=lines_for_owner(connector_type.lines, told.name_of(record.owner)),
    )


def _tools(descriptor: ConnectorDescriptor, servers: Mapping[str, MountedServer]) -> list[ConnectorToolView]:
    views: list[ConnectorToolView] = []
    for sub_service in descriptor.sub_services:
        title = mounted_title(descriptor, sub_service)
        server = servers[title]
        config = server.config
        skipped = instance.app._mcp_skipped_tools.get(title, {})
        for tool in server.kept_tools or []:
            served = server.served_name(tool.name)
            views.append(
                ConnectorToolView(
                    sub_service=sub_service,
                    name=tool.name,
                    served_name=served,
                    offered=selection_admits(served, config.include, config.exclude),
                    skipped=skipped.get(served),
                )
            )
    return views


async def _credential(record: CustomConnectorRecord) -> NoCredentialView | OAuthCredentialView | FormCredentialView:
    with connector_store_refusals():
        stored = await client_store.active_client_store().manual(record.connector_id)
    client = None
    if stored is not None:
        client = SignInClientView(client_id=stored.client_id, token_endpoint_auth_method=stored.auth_method)
    credential = record.credential
    if isinstance(credential, NoCredential):
        return NoCredentialView(client=client)
    if isinstance(credential, OAuthCredential):
        return OAuthCredentialView(**dict(credential), client=client)
    return FormCredentialView(**dict(credential), client=client)


async def _definition(record: CustomConnectorRecord, connector_type: ConnectorType, told: _Told) -> dict[str, Any]:
    """``record``'s definition, each connector and each variable it names shown as its owner reads it."""
    kinds = {field.field: field.kind for field in connector_type.definition}
    connectors = names_held(record, connector_type, "connectors")
    variables = names_held(record, connector_type, "variables")
    shown_connectors = await _connectors_named(connectors, record.owner, told) if connectors else {}
    shown_variables = await _variables_named(variables, record.owner, told) if variables else {}
    shown = {"connectors": shown_connectors, "variables": shown_variables}
    return {
        field: [shown[kinds[field]][each] for each in held] if kinds[field] in shown else held
        for field, held in record.definition.items()
    }


async def _connectors_named(connector_ids: Collection[str], owner: str, told: _Told) -> dict[str, dict[str, Any]]:
    """What ``owner`` reads of each of ``connector_ids``; an installed connector is nobody's."""
    ownership = dict(await custom_connectors_ownership())
    in_reach = await connectors_in_reach(owner, records=list(ownership.items()))
    named: dict[str, dict[str, Any]] = {}
    for each in connector_ids:
        entry, owned = in_reach.get(each), ownership.get(each)
        named[each] = {
            "id": each,
            "display_name": None if entry is None else entry.display_name,
            "owner_display_name": None if entry is None or owned is None else told.name_of(owned.owner),
        }
    return named


async def _variables_named(names: Collection[str], owner: str, told: _Told) -> dict[str, dict[str, Any]]:
    """What ``owner`` reads of each of the variables ``names``, never a value."""
    stored = [(name, held.record) for name, held in (await read_variables(names)).items()]
    in_reach = dict(await records_permitting_principal(owner, stored, OwnershipAct.READ))
    return {
        name: {
            "name": name,
            "secret": in_reach[name].secret if name in in_reach else None,
            "owner_display_name": told.name_of(in_reach[name].owner) if name in in_reach else None,
        }
        for name in names
    }


__all__ = ["connectors_view", "one_connector_view", "record_connector_view"]
