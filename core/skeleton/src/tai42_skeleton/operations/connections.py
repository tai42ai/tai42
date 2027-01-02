"""Connection operations — ``/api/connections/*`` over the connection service.

The caller's own connections and the deployment's shared ones; the connect, reconnect, confirm,
sub-service, settings, list-tools, share and disconnect acts. A connection is a personal owned record: a create
stamps the acting principal as its owner, a read reaches the owner and — for a shared one, whose
connector they reach — everyone, every other act is the owner's but the listing, which is anyone's
who may use the connection. The OAuth-completion door is NOT here: its ``{"data": {...}}`` body
carries a ``kind`` discriminator AND a load-bearing status code, which the adapter envelope cannot
express — it stays a native handler in the router.

The connect, reconnect and sub-service operations take the request-derived ``origin`` as a flat
argument the route's extractor computes at the HTTP edge, so the operation stays request-free. A
connect or reconnect that names a session's connect ask reads it before anything starts; a flow that
makes its connection at once ends in its answer, which completes the ask (a redirect's completion
does otherwise). An act decides on a connection's facts: a connection whose secrets no key opens is
still listed, read and disconnected.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import BaseModel, Field
from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.errors import (
    ConnectionRefusedByResolverError,
    ConnectionSealMismatchError,
    ConnectorClientRequiredError,
    ConnectorError,
    ConnectorOutOfReachError,
)
from tai42_contract.connectors.models import (
    CONNECTION_KIND,
    ConfirmAskRequest,
    ConnectAskOutcome,
    ConnectionFacts,
    ConnectionFlowView,
    ConnectionRecord,
    ConnectionSettingsRequest,
    ConnectionSettingsResponse,
    ConnectionsListResponse,
    ConnectionState,
    ConnectionView,
    DisconnectResponse,
    PatchSubServicesRequest,
    PatchSubServicesResponse,
    ReconnectRequest,
    StartConnectRequest,
    StartConnectResponse,
)
from tai42_contract.connectors.service import ConnectionConflictError, StartConnectResult
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.secrets import SecretText
from tai42_kit.db import component_store_configured

from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.authorization import NoOAuthWayError
from tai42_skeleton.connectors.oauth.crypto import ConnectorBlobUnreadableError
from tai42_skeleton.connectors.providers.registry import (
    ConnectorEntry,
    connectors_shown,
    get_connector,
    unusable_connectors,
)
from tai42_skeleton.connectors.runtime.probe import is_probed, probe
from tai42_skeleton.connectors.runtime.refresh import serve_record
from tai42_skeleton.connectors.runtime.resolver import resolved_of
from tai42_skeleton.connectors.service.connection_service.connect_ask import (
    complete_connect_ask,
    confirm_connect_ask,
    read_connect_ask,
)
from tai42_skeleton.connectors.service.connection_service.disconnect import disconnect as _service_disconnect
from tai42_skeleton.connectors.service.connection_service.listing import list_tools_again
from tai42_skeleton.connectors.service.connection_service.patch import patch_sub_services as _service_patch_sub_services
from tai42_skeleton.connectors.service.connection_service.persist import ConcurrentConnectionUpdateError
from tai42_skeleton.connectors.service.connection_service.settings import write_settings
from tai42_skeleton.connectors.service.connection_service.share import write_sharing
from tai42_skeleton.connectors.service.connection_service.start import start_connect as _service_start_connect
from tai42_skeleton.connectors.service.connection_service.start import start_reconnect
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_connection, open_record
from tai42_skeleton.connectors.store.redis_pg import token_store
from tai42_skeleton.connectors.store.reencrypt import reencrypt_connection_tokens
from tai42_skeleton.connectors.token_injection import managed_auth_of
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations.connection_views import record_view, stored_connection_view, stored_connection_views
from tai42_skeleton.operations.connector_store_gate import connector_store_refusals, require_connector_store
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.limits.person import NO_PRINCIPAL_ACTS
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.response_models.connectors import (
    ConnectionShareView,
    ConnectorReencryptResult,
    StartConnectOutcome,
)
from tai42_skeleton.ownership.check import acting_owns, check_act, records_permitting
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.standing import owned_create

logger = logging.getLogger(__name__)

# Hard cap on the connections-list ``limit`` query argument — a guard against an absurd page size,
# not a default (an absent ``limit`` returns every connection).
_MAX_LIST_LIMIT = 500

# Upper bound on a single sub-service reachability probe (credential read + MCP round-trip). The
# GET is idempotent, so a timeout reads as unreachable.
_SUB_SERVICE_PROBE_TIMEOUT_SECONDS = 8.0

# The machine-readable code a flow refusal carries when a connector's sign-in has no client: no
# vendor app is set, none is registrable, and the client-identity document is not available to it.
_CLIENT_CREDENTIALS_REQUIRED_CODE = "connector-client-credentials-required"


def _connection_not_found() -> NotFoundError:
    return NotFoundError("connection not found")


@contextmanager
def service_refusals() -> Iterator[None]:
    """Run the block — an act of the connection service — with the service's refusals raised as operation errors."""
    try:
        with connector_store_refusals():
            yield
    except (
        ConnectionConflictError,
        ConcurrentConnectionUpdateError,
        ConnectorBlobUnreadableError,
        ConnectionSealMismatchError,
    ) as exc:
        raise ConflictError(str(exc)) from exc
    except ConnectorClientRequiredError as exc:
        raise NotSupportedError(
            str(exc), extra={"code": _CLIENT_CREDENTIALS_REQUIRED_CODE, "connector_id": exc.connector_id}
        ) from exc
    except ConnectorOutOfReachError as exc:
        raise NotFoundError(str(exc)) from exc
    except ConnectionNotFoundError as exc:
        raise _connection_not_found() from exc
    except (ConnectionRefusedByResolverError, NoOAuthWayError, ValueError, oauth_client.OAuthError) as exc:
        # An off-list Origin surfaces as RedirectUriNotAllowedError (an OAuthError): a clean 400.
        raise BadRequestError(str(exc)) from exc


# -- Reading a connection ----------------------------------------------------


async def _connection_or_404(connection_id: str, *, include_expired: bool = False) -> StoredConnection:
    """The connection ``connection_id`` names, its secrets unopened; a miss — or no store configured — is a 404.

    ``include_expired`` reaches a lapsed session's too.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        raise _connection_not_found()
    try:
        return await load_connection(connection_id, include_expired=include_expired, durable=True)
    except ConnectionNotFoundError as exc:
        raise _connection_not_found() from exc


async def _facts_or_404(connection_id: str) -> ConnectionFacts:
    return (await _connection_or_404(connection_id)).facts


# -- Reachability probing (single-connection GET only) -----------------------


async def _probe_unreachable(facts: ConnectionFacts) -> list[str]:
    """Probe every enabled sub-service concurrently and return the ones that did not answer.

    Reachability is computed live (never stored); a sub-service that is not probed is not told of. A
    connection whose connector no installed item ships has nothing reachable, so every enabled
    sub-service is unreachable.
    """
    try:
        entry = get_connector(facts.connector_id)
    except KeyError:
        return list(facts.enabled_sub_services)
    sub_services = [each for each in facts.enabled_sub_services if is_probed(entry.descriptor, each)]
    reachable = await asyncio.gather(*(_probe_sub_service(facts, entry, sub_service) for sub_service in sub_services))
    return [sub_service for sub_service, ok in zip(sub_services, reachable, strict=True) if not ok]


async def _probe_sub_service(facts: ConnectionFacts, entry: ConnectorEntry, sub_service: str) -> bool:
    """Whether ``sub_service`` answers a live MCP reachability probe with the record's credential, read-only.

    The credential is read without a refresh (no lock, no exchange, no state write): a connection
    that would need one yields no credential and the sub-service reads unreachable. A timeout or a
    connector error is a logged, deliberate unreachable classification — never a 500.
    """
    try:
        async with asyncio.timeout(_SUB_SERVICE_PROBE_TIMEOUT_SECONDS):
            served = await serve_record(facts.connection_id, allow_refresh=False)
            if served is None:
                return False
            return await probe(entry.descriptor, sub_service, auth=managed_auth_of(resolved_of(served)))
    except (ConnectorError, TimeoutError) as exc:
        logger.info(
            "connectors: sub-service %s/%s classified unreachable on probe: %s",
            facts.connection_id,
            sub_service,
            exc,
        )
        return False


async def _outcome(result: StartConnectResult | ConnectionRecord, ask: str | None) -> dict[str, Any]:
    """The flow's answer: the page a redirect flow opens, or the connection made at once with its ask completed."""
    if isinstance(result, StartConnectResult):
        return StartConnectResponse(flow_id=result.flow_id, authorize_url=result.authorize_url).model_dump(mode="json")
    return await _flow_view(result, await complete_connect_ask(result, ask))


async def _flow_view(record: ConnectionRecord, ask_outcome: ConnectAskOutcome) -> dict[str, Any]:
    """The view of ``record`` with what its flow says of the ask it named."""
    view = (await record_view(record)).model_dump(mode="json")
    return {**view, **ask_outcome.model_dump(exclude_none=True)}


# -- The connections (reads) -------------------------------------------------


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
    errors=[BadRequestError, NotSupportedError],
    request_model=ConnectionsListQuery,
    response_model=ConnectionsListResponse,
)
async def list_connections(state: str | None = None, limit: int | None = None) -> dict[str, Any]:
    """The caller's own connections and the deployment's shared ones of connectors shown to them, as secret-free views.

    A connector is shown to whoever reaches it, themselves or through a preset or an agent they may use.

    ``state`` filters the returned items; ``limit`` caps their number (``total`` still reports the
    full match count). ``unhealthy`` counts every listed connection not served to the caller — not
    ``connected``, or its connector one they may not use — independent of the filter and limit.
    """
    state_filter = _parse_state(state)
    if limit is not None and not 1 <= limit <= _MAX_LIST_LIMIT:
        raise BadRequestError(f"limit must be between 1 and {_MAX_LIST_LIMIT}")
    # OFF gate: with no store configured there are no connections — the honest empty collection.
    if not component_store_configured(SKELETON_COMPONENT):
        return ConnectionsListResponse(items=[], total=0, unhealthy=0).model_dump(mode="json")
    connections = {each.facts.connection_id: each for each in await token_store().live_connections()}
    permitted = await records_permitting(
        [(connection_id, each.facts) for connection_id, each in connections.items()],
        OwnershipAct.READ,
    )
    principal = acting_principal()
    shown = await connectors_shown(principal)
    reached = [
        connections[connection_id]
        for connection_id, facts in permitted
        if acting_owns(facts) or facts.connector_id in shown
    ]
    unusable = await unusable_connectors({each.facts.connector_id for each in reached}, principal, shown=shown)
    unhealthy = sum(1 for each in reached if each.facts.state != "connected" or each.facts.connector_id in unusable)
    matched = [each for each in reached if state_filter is None or each.facts.state == state_filter]
    with service_refusals():
        items = await stored_connection_views(matched if limit is None else matched[:limit], unusable)
    return ConnectionsListResponse(items=items, total=len(matched), unhealthy=unhealthy).model_dump(mode="json")


@operation(
    summary="Get a connection",
    tags=["connections"],
    errors=[NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=ConnectionView,
)
async def get_connection(connection_id: str) -> dict[str, Any]:
    """One connection's secret-free view, with live sub-service reachability; an unknown id is a 404.

    Another's connection of a connector not shown to the caller is out of their reach with it.
    """
    connection = await _connection_or_404(connection_id)
    facts = connection.facts
    await check_act(facts, OwnershipAct.READ, name=connection_id)
    shown = None if acting_owns(facts) else await connectors_shown(acting_principal())
    if shown is not None and facts.connector_id not in shown:
        raise RecordOutOfReachError(CONNECTION_KIND, connection_id)
    with service_refusals():
        view = await stored_connection_view(connection, shown=shown)
    unreachable = await _probe_unreachable(facts)
    return view.model_copy(update={"unreachable_sub_services": unreachable}).model_dump(mode="json")


# -- The acts on a connection ------------------------------------------------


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
    way: str,
    origin: str,
    fields: dict[str, SecretText] | None = None,
    return_url: str | None = None,
    ask: str | None = None,
) -> dict[str, Any]:
    """Connect the acting principal's account under exactly one of the connector's ways.

    An ``oauth`` or ``external`` way answers the URL to open; a ``form`` or ``none`` way stores the
    connection and answers it.
    ``ask`` names a session's connect ask of the connector, read before anything starts — its
    refusal the request's answer — and completed at the flow's end.
    """
    require_connector_store()
    if ask is not None:
        await read_connect_ask(ask, connector_id)
    async with owned_create(CONNECTION_KIND) as owner:
        with service_refusals():
            result = await _service_start_connect(
                owner=owner,
                connector_id=connector_id,
                way=way,
                fields=fields or {},
                return_url=return_url,
                origin=origin,
                ask=ask,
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
    fields: dict[str, SecretText] | None = None,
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
        read=lambda: _facts_or_404(connection_id),
    ) as facts:
        if ask is not None:
            await read_connect_ask(ask, facts.connector_id)
        with service_refusals():
            result = await start_reconnect(
                connection_id=connection_id,
                way=way,
                fields=fields or {},
                return_url=return_url,
                origin=origin,
                ask=ask,
            )
    return await _outcome(result, ask)


@operation(
    summary="Say yes to a connect ask's question",
    tags=["connections"],
    destructive=True,
    errors=[BadRequestError, ConflictError, ForbiddenError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ConfirmAskRequest,
    response_model=ConnectionFlowView,
)
async def confirm_ask(connection_id: str, ask: str) -> dict[str, Any]:
    """Say yes to the question ``ask`` was left open on, over the connection its flow made; the owner's act.

    The ask is completed again with the connection, nothing of the connection changed; the answer
    says what became of the ask, as a connect's does.
    """
    connection = await _connection_or_404(connection_id)
    await check_act(connection.facts, OwnershipAct.EDIT, name=connection_id)
    with service_refusals():
        record = open_record(connection)
        outcome = await confirm_connect_ask(record, ask)
    return await _flow_view(record, outcome)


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
        read=lambda: _facts_or_404(connection_id),
    ):
        with service_refusals():
            result = await _service_patch_sub_services(
                connection_id=connection_id, desired=enabled_sub_services, return_url=return_url, origin=origin
            )
    return PatchSubServicesResponse(
        connection_id=result.connection_id,
        enabled_sub_services=result.enabled_sub_services,
        consent_required=result.consent_required,
        flow_id=result.flow_id,
        authorize_url=result.authorize_url,
    ).model_dump(mode="json")


@operation(
    summary="Set a connection's own settings",
    tags=["connections"],
    destructive=True,
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ConnectionSettingsRequest,
    response_model=ConnectionSettingsResponse,
)
async def set_connection_settings(connection_id: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Replace the connection's own settings with ``settings``; the owner's act.

    ``settings`` takes the shape of its connector's ``connection_settings_schema``. The installation's
    value stands for one left out; an empty object leaves none of its own.
    """
    async with owners_write(
        CONNECTION_KIND,
        connection_id,
        OwnershipAct.EDIT,
        read=lambda: _facts_or_404(connection_id),
    ):
        with service_refusals():
            stored = await write_settings(connection_id=connection_id, settings=settings)
    return ConnectionSettingsResponse(connection_id=connection_id, settings=stored).model_dump(mode="json")


@operation(
    summary="List a connection's tools again",
    tags=["connections"],
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, OperationFailedError],
    response_model=ConnectionView,
)
async def list_connection_tools(connection_id: str) -> dict[str, Any]:
    """List the tools of the connection's enabled sub-services again and serve them, the connection unchanged.

    For anyone who may use the connection; to any other, and for one that cannot be used as it
    stands, a 400 with the text its use is refused with.
    """
    require_connector_store()
    principal = acting_principal()
    if principal is None:
        raise OperationFailedError(NO_PRINCIPAL_ACTS)
    with service_refusals():
        await list_tools_again(connection_id, principal)
        view = await stored_connection_view(await _connection_or_404(connection_id))
    return view.model_dump(mode="json")


@operation(
    summary="Disconnect a connection",
    tags=["connections"],
    destructive=True,
    errors=[NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=DisconnectResponse,
)
async def disconnect(connection_id: str) -> dict[str, Any]:
    """Disconnect (purge) a connection, lapsed or live, its grant revoked at the vendor; the owner's act.

    One whose secrets cannot be opened is purged too, its grant told as not revoked.
    """

    async def read() -> ConnectionFacts:
        return (await _connection_or_404(connection_id, include_expired=True)).facts

    async with owners_write(CONNECTION_KIND, connection_id, OwnershipAct.DELETE, read=read):
        with service_refusals():
            result = await _service_disconnect(connection_id=connection_id)
    return DisconnectResponse(
        connection_id=result.connection_id,
        vendor_revocation=result.vendor_revocation,
        vendor_status=result.vendor_status,
    ).model_dump(mode="json")


async def _share(connection_id: str, share_with: ShareWith | None) -> tuple[SharedRecordView, str | None]:
    """The connection's sharing after the act, and the id of the connection it replaced."""
    replaced: str | None = None

    async def write(updated: ConnectionFacts) -> None:
        nonlocal replaced
        with service_refusals():
            replaced = await write_sharing(updated)

    view = await share_record(
        CONNECTION_KIND,
        connection_id,
        share_with,
        read=lambda: _facts_or_404(connection_id),
        write=write,
    )
    return view, replaced


@operation(
    summary="Share a connection with the deployment",
    tags=["connections"],
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=ConnectionShareView,
)
async def share_connection(connection_id: str, share_with: ShareWith) -> dict[str, Any]:
    """Mark the connection the deployment's shared one of its connector; the administrator owner's act.

    A connection is shared with ``*`` alone: any other ``with`` is a 400. For a ``one`` connector, a
    share where the deployment shares another replaces that one — its grant revoked at the vendor,
    the record written its owner's private one in state ``revoked`` with the reason, its id the
    answer's ``replaced_connection_id``; the shared one shared again is answered unchanged. Any other
    share of a connection whose connector the owner may not use is a 404.
    """
    view, replaced = await _share(connection_id, share_with)
    return ConnectionShareView(**view.model_dump(), replaced_connection_id=replaced).model_dump(mode="json")


@operation(
    summary="Unshare a connection",
    tags=["connections"],
    errors=[BadRequestError, ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_connection(connection_id: str) -> dict[str, Any]:
    """Make the deployment's shared connection private to its owner again; the owner's act.

    An owner whose live private connection of a ``one`` connector holds the slot is refused with its
    ``409``; a lapsed one holding it is purged by the write. A private connection is answered
    unchanged.
    """
    view, _ = await _share(connection_id, None)
    return view.model_dump(mode="json")


# -- KEK rotation sweep ------------------------------------------------------


@operation(
    summary="Re-encrypt connection tokens, client credentials and secret variables under the current KEK",
    tags=["connections"],
    authority_changing=True,
    errors=[NotSupportedError],
    response_model=ConnectorReencryptResult,
)
async def reencrypt_connector_tokens() -> dict[str, Any]:
    """Re-encrypt every connection, client credential and secret variable under the current ``CONNECTORS_KEK``.

    The KEK-rotation convergence sweep: after ``CONNECTORS_KEK`` is rotated (new current key, old
    key moved to ``CONNECTORS_KEK_PREVIOUS``), this rewrites every connection blob, stored OAuth
    client blob and secret variable's value still under a previous key so the previous key can be
    retired. Idempotent — a blob already under the current key is skipped. A blob no configured key
    can open is counted and named, never silently dropped. A missing/malformed current
    ``CONNECTORS_KEK`` is a named 501.
    """
    require_connector_store()
    with service_refusals():
        return await reencrypt_connection_tokens()


__all__ = ["service_refusals"]
