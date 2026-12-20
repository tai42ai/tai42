"""Connection operations — ``/api/connections/*`` over the connection service.

The directory of installed services that carry a connector; the caller's own connections and the
deployment's shared ones (secret-free views); the connect, reconnect, sub-service, share and
disconnect acts. A connection is a personal owned record: a create stamps the acting principal as
its owner, a read reaches the owner and — for a shared one — everyone, every other act is the
owner's. The OAuth-completion door is NOT here: its ``{"data": {...}}`` body carries a ``kind``
discriminator AND a load-bearing status code, which the adapter envelope cannot express — it stays
a native handler in the router.

The connect, reconnect and sub-service operations take the request-derived ``origin`` as a flat
argument the route's extractor computes at the HTTP edge, so the operation stays request-free. A
connect or reconnect that names a session's connect ask reads it before anything starts; a ``form``
way's flow ends in its answer, which completes the ask (an ``oauth`` way's completion does).
Connection views NEVER carry tokens or form values — only the stored, non-secret record fields.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Any

from pydantic import BaseModel, Field
from tai42_contract.connectors.errors import ConnectorClientRequiredError, ConnectorError
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import (
    CONNECTION_KIND,
    ConnectionRecord,
    ConnectionsListResponse,
    ConnectionState,
    ConnectionView,
    ConnectorCategoryView,
    ConnectorsResponse,
    ConnectorView,
    ConnectorWayView,
    DisconnectResponse,
    PatchSubServicesRequest,
    PatchSubServicesResponse,
    ReconnectRequest,
    StartConnectRequest,
    StartConnectResponse,
    SubServiceView,
)
from tai42_contract.connectors.service import ConnectionConflictError, StartConnectResult
from tai42_contract.ownership import OwnershipAct
from tai42_kit.db import component_store_configured

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.crypto import ConnectorEncryptionConfigError
from tai42_skeleton.connectors.providers.registry import get_connector, list_connectors
from tai42_skeleton.connectors.runtime.probe import probe
from tai42_skeleton.connectors.runtime.refresh import serve_record
from tai42_skeleton.connectors.runtime.resolver import resolved_of
from tai42_skeleton.connectors.service import connection_service
from tai42_skeleton.connectors.service.connection_service.connect_ask import complete_connect_ask, read_connect_ask
from tai42_skeleton.connectors.service.connection_service.ownership import CONNECTION_FEATURE
from tai42_skeleton.connectors.store.catalog_store import fetch_categories
from tai42_skeleton.connectors.store.client_store import ConnectorStoreNotConfiguredError
from tai42_skeleton.connectors.store.persistence import (
    ConnectionNotFoundError,
    ServedRecord,
    load_all_records,
    load_record,
    load_served_record_or_none,
)
from tai42_skeleton.connectors.store.reencrypt import reencrypt_connection_tokens
from tai42_skeleton.connectors.token_injection import managed_auth_of
from tai42_skeleton.db import SKELETON_COMPONENT, not_configured_message
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    operation,
)
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.response_models.connectors import ConnectorReencryptResult, StartConnectOutcome
from tai42_skeleton.ownership import check_act, owned_create, owners_write, records_permitting

logger = logging.getLogger(__name__)

# Hard cap on the connections-list ``limit`` query argument — a guard against an absurd page size,
# not a default (an absent ``limit`` returns every connection).
_MAX_LIST_LIMIT = 500

# Upper bound on a single sub-service reachability probe (credential read + MCP round-trip). The
# GET is idempotent, so a timeout reads as unreachable.
_SUB_SERVICE_PROBE_TIMEOUT_SECONDS = 8.0

# The machine-readable code a refusal carries when the connection store is unconfigured.
_NOT_CONFIGURED_CODE = "connectors-not-configured"

# The machine-readable code a flow refusal carries when a connector's sign-in has no client: no
# vendor app is set, none is registrable, and the client-identity document is not available to it.
_CLIENT_CREDENTIALS_REQUIRED_CODE = "connector-client-credentials-required"

# The machine-readable code the KEK-rotation sweep refusal carries when the CURRENT
# ``CONNECTORS_KEK`` is missing or malformed.
_KEK_MISCONFIGURED_CODE = "connectors-kek-misconfigured"


def _require_store() -> None:
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message("connector token store"), extra={"code": _NOT_CONFIGURED_CODE})


def _not_supported_from_client_required(exc: ConnectorClientRequiredError) -> NotSupportedError:
    """Map a connector with no client to sign in with to a named, actionable 501 naming the connector."""
    return NotSupportedError(
        str(exc), extra={"code": _CLIENT_CREDENTIALS_REQUIRED_CODE, "connector_id": exc.connector_id}
    )


# -- Serialization (through the contract wire models; never leaks secrets) ----


def connector_view(entry: InstalledConnector) -> ConnectorView:
    """The directory row of an installed item's connector: its ways and its cardinality."""
    descriptor = entry.connector
    return ConnectorView(
        id=descriptor.id,
        item=entry.item,
        display_name=entry.display_name,
        description=entry.description,
        icon_url=entry.icon_url,
        category=descriptor.category,
        cardinality=entry.cardinality,
        ways=[
            ConnectorWayView(id=way.id, label=way.label, kind=way.credential.kind, fields=list(way.credential.fields))
            for way in descriptor.ways
        ],
        sub_services=[
            SubServiceView(id=s.id, display_name=s.display_name, description=s.description, scopes=list(s.scopes))
            for s in descriptor.sub_services.values()
        ],
    )


def connection_view(
    record: ConnectionRecord, *, single: bool, unreachable_sub_services: list[str] | None = None
) -> ConnectionView:
    """The secret-free view of ``record``; ``unreachable_sub_services`` is the single GET's live probe.

    ``single`` is the record's row's slot flag as the store holds it, which ``holds_slot`` serves
    (:func:`_holds_slot`).
    """
    return ConnectionView(
        connection_id=record.connection_id,
        connector_id=record.connector_id,
        way=record.way,
        kind=record.kind,
        owner=record.owner,
        visibility=record.visibility,
        account_identity=record.account_identity,
        state=record.state,
        state_text=record.state_text,
        vendor_revocation=record.vendor_revocation,
        holds_slot=_holds_slot(record.connector_id, single),
        enabled_sub_services=record.enabled_sub_services,
        granted_scopes=record.granted_scopes,
        scopes_wanted=record.scopes_wanted,
        unreachable_sub_services=unreachable_sub_services or [],
        created_at=record.created_at,
    )


def _holds_slot(connector_id: str, single: bool) -> bool | None:
    """Whether a record of ``connector_id`` whose row's slot flag is ``single`` holds its slot; ``None`` for no slot.

    A ``one`` connector's record holds its slot where its row is ``single``; a ``many`` connector's
    has none. A connector no installed item ships has no cardinality to read: its record holds a
    slot where its row is ``single``, and reads as having none otherwise.
    """
    try:
        cardinality = get_connector(connector_id).cardinality
    except KeyError:
        return True if single else None
    return single if cardinality == "one" else None


async def _served_or_404(connection_id: str) -> ServedRecord:
    """The live record ``connection_id`` names, beside its row's slot; a miss — or no store configured — is a 404."""
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotFoundError("connection not found")
    served = await load_served_record_or_none(connection_id)
    if served is None:
        raise NotFoundError("connection not found")
    return served


async def _record_or_404(connection_id: str) -> ConnectionRecord:
    """The live record ``connection_id`` names; a miss — or no store configured — is a 404."""
    return (await _served_or_404(connection_id)).record


async def _purgeable_record_or_404(connection_id: str) -> ConnectionRecord:
    """The record ``connection_id`` names, a lapsed session's included (it stays purgeable); a miss is a 404."""
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotFoundError("connection not found")
    try:
        return await load_record(connection_id, include_expired=True)
    except ConnectionNotFoundError as exc:
        raise NotFoundError("connection not found") from exc


# -- Reachability probing (single-connection GET only) -----------------------


async def _probe_unreachable(record: ConnectionRecord) -> list[str]:
    """Probe every enabled sub-service concurrently and return the ones that did not answer.

    Reachability is computed live (never stored). A connection whose connector no installed item
    ships has nothing reachable, so every enabled sub-service is unreachable.
    """
    try:
        entry = get_connector(record.connector_id)
    except KeyError:
        return list(record.enabled_sub_services)
    sub_services = list(record.enabled_sub_services)
    reachable = await asyncio.gather(*(_probe_sub_service(record, entry, sub_service) for sub_service in sub_services))
    return [sub_service for sub_service, ok in zip(sub_services, reachable, strict=True) if not ok]


async def _probe_sub_service(record: ConnectionRecord, entry: InstalledConnector, sub_service: str) -> bool:
    """Whether ``sub_service`` answers a live MCP reachability probe with the record's credential, read-only.

    The credential is read without a refresh (no lock, no exchange, no state write): a connection
    that would need one yields no credential and the sub-service reads unreachable. A timeout or a
    connector error is a logged, deliberate unreachable classification — never a 500.
    """
    try:
        async with asyncio.timeout(_SUB_SERVICE_PROBE_TIMEOUT_SECONDS):
            served = await serve_record(record.connection_id, allow_refresh=False)
            if served is None:
                return False
            return await probe(entry.connector, sub_service, auth=managed_auth_of(resolved_of(served)))
    except (ConnectorError, TimeoutError) as exc:
        logger.info(
            "connectors: sub-service %s/%s classified unreachable on probe: %s",
            record.connection_id,
            sub_service,
            exc,
        )
        return False


async def _outcome(result: StartConnectResult | ConnectionRecord, ask: str | None) -> dict[str, Any]:
    """The flow's answer: an ``oauth`` way's authorize URL, or a ``form`` way's record with its ask completed."""
    if isinstance(result, StartConnectResult):
        return StartConnectResponse(flow_id=result.flow_id, authorize_url=result.authorize_url).model_dump(mode="json")
    ask_outcome = await complete_connect_ask(result, ask)
    # A record an act answers was written claiming its slot: the act's write committed it.
    view = connection_view(result, single=connection_service.slot_of(result).single).model_dump(mode="json")
    return {**view, **ask_outcome.model_dump(exclude_none=True)}


# -- The directory and the connections (reads) -------------------------------


@operation(
    summary="List the installed services with a connector", tags=["connections"], response_model=ConnectorsResponse
)
async def list_connectors_directory() -> dict[str, Any]:
    """The installed services that carry a connector — each with its ways and cardinality — and the categories.

    Connectors come from the in-memory registry (populated from the manifest's ``connectors`` list
    at boot/reload), so they list regardless of store configuration. The category groupings live in
    the connector store's Postgres, so they are served only when that store is configured.
    """
    connectors = [connector_view(entry) for entry in list_connectors()]
    if component_store_configured(SKELETON_COMPONENT):
        categories = [
            ConnectorCategoryView(id=category.id, display_name=category.display_name, sort_order=category.sort_order)
            for category in await fetch_categories()
        ]
    else:
        categories = []
    return ConnectorsResponse(connectors=connectors, categories=categories).model_dump(mode="json")


class ConnectionsListQuery(BaseModel):
    """The connections listing's optional ``?state=`` filter and ``?limit=`` page cap.

    Spec metadata only — the door parses its query at the HTTP edge.
    """

    state: ConnectionState | None = Field(default=None, description="Restrict items to this state; omit for all.")
    limit: int | None = Field(
        default=None,
        ge=1,
        le=_MAX_LIST_LIMIT,
        description="Cap the number of returned items; total still reports the full match count.",
    )


_STATES: tuple[ConnectionState, ...] = ("connected", "expired", "revoked", "error")


def _parse_state(state: str | None) -> ConnectionState | None:
    if state is None:
        return None
    for known in _STATES:
        if state == known:
            return known
    raise BadRequestError(f"invalid state filter {state!r}; expected one of: {', '.join(_STATES)}")


@operation(
    summary="List connections",
    tags=["connections"],
    errors=[BadRequestError],
    request_model=ConnectionsListQuery,
    response_model=ConnectionsListResponse,
)
async def list_connections(state: str | None = None, limit: int | None = None) -> dict[str, Any]:
    """The caller's own connections and the deployment's shared ones, as secret-free views, each with its ``way``.

    ``state`` filters the returned items; ``limit`` caps their number (``total`` still reports the
    full match count). ``unhealthy`` counts every listed connection not ``connected``, independent
    of the filter and limit.
    """
    state_filter = _parse_state(state)
    if limit is not None and not 1 <= limit <= _MAX_LIST_LIMIT:
        raise BadRequestError(f"limit must be between 1 and {_MAX_LIST_LIMIT}")
    # OFF gate: with no store configured there are no connections — the honest empty collection.
    if not component_store_configured(SKELETON_COMPONENT):
        return ConnectionsListResponse(items=[], total=0, unhealthy=0).model_dump(mode="json")
    keyed = [(served, served.record) for served in await load_all_records()]
    reached = [
        served for served, _record in await records_permitting(keyed, OwnershipAct.READ, feature=CONNECTION_FEATURE)
    ]
    unhealthy = sum(1 for served in reached if served.record.state != "connected")
    matched = [served for served in reached if state_filter is None or served.record.state == state_filter]
    page = matched if limit is None else matched[:limit]
    return ConnectionsListResponse(
        items=[connection_view(served.record, single=served.single) for served in page],
        total=len(matched),
        unhealthy=unhealthy,
    ).model_dump(mode="json")


@operation(
    summary="Get a connection",
    tags=["connections"],
    errors=[NotFoundError, *OWNER_ACT_ERRORS],
    response_model=ConnectionView,
)
async def get_connection(connection_id: str) -> dict[str, Any]:
    """One connection's secret-free view, with live sub-service reachability; an unknown id is a 404."""
    served = await _served_or_404(connection_id)
    await check_act(served.record, OwnershipAct.READ, name=connection_id, feature=CONNECTION_FEATURE)
    unreachable = await _probe_unreachable(served.record)
    return connection_view(served.record, single=served.single, unreachable_sub_services=unreachable).model_dump(
        mode="json"
    )


# -- Connect / reconnect / sub-services / share / disconnect (acts) ----------


async def _service_call[T](call: Awaitable[T]) -> T:
    """Await a connection-service act, mapping its refusals to the operation errors."""
    try:
        return await call
    except ConnectionConflictError as exc:
        raise ConflictError(str(exc)) from exc
    except ConnectorClientRequiredError as exc:
        raise _not_supported_from_client_required(exc) from exc
    except ConnectorStoreNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": _NOT_CONFIGURED_CODE}) from exc
    except connection_service.ConnectionNotFoundError as exc:
        raise NotFoundError("connection not found") from exc
    except (ValueError, oauth_client.OAuthError) as exc:
        # An off-list Origin surfaces as RedirectUriNotAllowedError (an OAuthError): a clean 400.
        raise BadRequestError(str(exc)) from exc


@operation(
    summary="Connect an account",
    tags=["connections"],
    destructive=True,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, NotSupportedError],
    request_model=StartConnectRequest,
    response_model=StartConnectOutcome,
)
async def start_connect(
    connector_id: str,
    origin: str,
    way: str | None = None,
    fields: dict[str, str] | None = None,
    return_url: str | None = None,
    ask: str | None = None,
) -> dict[str, Any]:
    """Connect the acting principal's account under exactly one of the connector's ways.

    An ``oauth`` way answers the authorize URL; a ``form`` way stores the connection and answers it.
    ``ask`` names a session's connect ask of the connector, read before anything starts — its
    refusal the request's answer — and completed at the flow's end.
    """
    _require_store()
    if ask is not None:
        await read_connect_ask(ask, connector_id)
    async with owned_create(CONNECTION_KIND) as owner:
        result = await _service_call(
            connection_service.start_connect(
                owner=owner,
                connector_id=connector_id,
                way=way,
                fields=fields or {},
                return_url=return_url,
                origin=origin,
                ask=ask,
            )
        )
    return await _outcome(result, ask)


@operation(
    summary="Reconnect a connection",
    tags=["connections"],
    destructive=True,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ReconnectRequest,
    response_model=StartConnectOutcome,
)
async def reconnect(
    connection_id: str,
    origin: str,
    way: str | None = None,
    fields: dict[str, str] | None = None,
    return_url: str | None = None,
    ask: str | None = None,
) -> dict[str, Any]:
    """Re-run the connection's recorded way, or re-make it under another; the owner's act.

    ``ask`` names a session's connect ask of the connection's connector, read before anything starts
    and completed at the flow's end, as a connect's is.
    """
    async with owners_write(
        CONNECTION_KIND,
        connection_id,
        OwnershipAct.EDIT,
        feature=CONNECTION_FEATURE,
        read=lambda: _record_or_404(connection_id),
    ) as record:
        if ask is not None:
            await read_connect_ask(ask, record.connector_id)
        result = await _service_call(
            connection_service.start_reconnect(
                connection_id=connection_id,
                way=way,
                fields=fields or {},
                return_url=return_url,
                origin=origin,
                ask=ask,
            )
        )
    return await _outcome(result, ask)


@operation(
    summary="Change a connection's enabled sub-services",
    tags=["connections"],
    destructive=True,
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=PatchSubServicesRequest,
    response_model=PatchSubServicesResponse,
)
async def patch_sub_services(
    connection_id: str,
    enabled_sub_services: list[str],
    origin: str,
    return_url: str | None = None,
) -> dict[str, Any]:
    """Toggle a connection's enabled sub-services; the owner's act."""
    async with owners_write(
        CONNECTION_KIND,
        connection_id,
        OwnershipAct.EDIT,
        feature=CONNECTION_FEATURE,
        read=lambda: _record_or_404(connection_id),
    ):
        result = await _service_call(
            connection_service.patch_sub_services(
                connection_id=connection_id, desired=enabled_sub_services, return_url=return_url, origin=origin
            )
        )
    return PatchSubServicesResponse(
        connection_id=result.connection_id,
        enabled_sub_services=result.enabled_sub_services,
        consent_required=result.consent_required,
        flow_id=result.flow_id,
        authorize_url=result.authorize_url,
    ).model_dump(mode="json")


@operation(
    summary="Disconnect a connection",
    tags=["connections"],
    destructive=True,
    errors=[NotFoundError, *OWNER_ACT_ERRORS],
    response_model=DisconnectResponse,
)
async def disconnect(connection_id: str) -> dict[str, Any]:
    """Disconnect (purge) a connection, its grant revoked at the vendor; the owner's act."""
    async with owners_write(
        CONNECTION_KIND,
        connection_id,
        OwnershipAct.DELETE,
        feature=CONNECTION_FEATURE,
        read=lambda: _purgeable_record_or_404(connection_id),
    ):
        result = await _service_call(connection_service.disconnect(connection_id=connection_id))
    return DisconnectResponse(
        connection_id=result.connection_id,
        upstream_revoke_outcome=result.upstream_revoke_outcome,
        upstream_revoke_status=result.upstream_revoke_status,
    ).model_dump(mode="json")


async def _share(connection_id: str, share_with: ShareWith | None) -> dict[str, Any]:
    async def write(updated: ConnectionRecord) -> None:
        await _service_call(connection_service.write_sharing(updated))

    view = await share_record(
        CONNECTION_KIND,
        connection_id,
        share_with,
        feature=CONNECTION_FEATURE,
        read=lambda: _record_or_404(connection_id),
        write=write,
    )
    return view.model_dump(mode="json")


@operation(
    summary="Share a connection with the deployment",
    tags=["connections"],
    errors=[BadRequestError, NotFoundError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_connection(connection_id: str, share_with: ShareWith) -> dict[str, Any]:
    """Mark the connection the deployment's shared one of its connector; the administrator owner's act.

    A connection is shared with ``*`` alone: any other ``with`` is a 400. For a ``one`` connector, a
    share where the deployment shares another replaces that one — its grant revoked at the vendor,
    the record written its owner's private one in state ``revoked`` with the reason; the shared one
    shared again is answered unchanged. Any other share of a connection whose connector no installed
    item ships is a 400.
    """
    return await _share(connection_id, share_with)


@operation(
    summary="Unshare a connection",
    tags=["connections"],
    errors=[BadRequestError, ConflictError, NotFoundError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_connection(connection_id: str) -> dict[str, Any]:
    """Make the deployment's shared connection private to its owner again; the owner's act.

    An owner whose live private connection of a ``one`` connector holds the slot is refused with its
    ``409``; a lapsed one holding it is purged by the write. A private connection is answered
    unchanged; any other unshare of one whose connector no installed item ships is a 400.
    """
    return await _share(connection_id, None)


# -- KEK rotation sweep ------------------------------------------------------


@operation(
    summary="Re-encrypt connection tokens and client credentials under the current KEK",
    tags=["connections"],
    authority_changing=True,
    errors=[NotSupportedError],
    response_model=ConnectorReencryptResult,
)
async def reencrypt_connector_tokens() -> dict[str, Any]:
    """Re-encrypt every stored connection and client credential under the current ``CONNECTORS_KEK``.

    The KEK-rotation convergence sweep: after ``CONNECTORS_KEK`` is rotated (new current key, old
    key moved to ``CONNECTORS_KEK_PREVIOUS``), this rewrites every connection blob and every stored
    OAuth client blob still under a previous key so the previous key can be retired. Idempotent — a
    blob already under the current key is skipped. A blob no configured key can open is counted and
    named, never silently dropped. A missing/malformed current ``CONNECTORS_KEK`` is a named 501.
    """
    _require_store()
    try:
        return await reencrypt_connection_tokens()
    except ConnectorStoreNotConfiguredError as exc:
        raise NotSupportedError(str(exc), extra={"code": _NOT_CONFIGURED_CODE}) from exc
    except ConnectorEncryptionConfigError as exc:
        raise NotSupportedError(str(exc), extra={"code": _KEK_MISCONFIGURED_CODE}) from exc


__all__ = ["connection_view", "connector_view"]
