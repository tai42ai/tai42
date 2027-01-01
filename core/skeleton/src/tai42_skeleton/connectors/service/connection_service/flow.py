"""Start the flow of a way the person finishes elsewhere: an ``oauth`` way's sign-in, an ``external`` way's page.

Either persists a single-use flow state and answers the URL the person opens, which carries a signed
``state`` with the ``flow_id`` (CSRF guard) and ``origin``, this deployment's own.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from urllib.parse import urlencode

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorWay
from tai42_contract.connectors.service import FlowOperation, StartConnectResult
from tai42_contract.connectors.types import OAuthCredential

from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.connectors.connection_steps import exchange_step
from tai42_skeleton.connectors.custom.store import read_custom_connector
from tai42_skeleton.connectors.oauth import authorization, redirect, state
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, MarketplaceSource
from tai42_skeleton.connectors.store import client_store


@dataclass(frozen=True)
class Flow:
    """What a flow is started for.

    ``turned_on`` are the sub-services its completion enables beside those the connection has then;
    ``record`` is the connection a reconnect or a consent gives a new credential; ``ask`` the connect
    ask the completion answers.
    """

    entry: ConnectorEntry
    way: ConnectorWay
    owner: str
    turned_on: Collection[str]
    return_url: str
    origin: str
    operation: FlowOperation
    record: ConnectionRecord | None = None
    ask: str | None = None


async def start_oauth_flow(flow: Flow) -> StartConnectResult:
    """Persist the state of a sign-in of ``flow``'s ``oauth`` way and build its authorize URL.

    The origin and the flow's redirect URI (this deployment's own callback) are validated against
    the redirect allow-list before anything is discovered or stored, so a spoofed ``Origin`` header
    cannot mint a deployment-signed state pointing off-list.
    The authorization and the client are resolved before the flow record is written, which records
    the issuer of the validated metadata; a discovered sign-in of a connector with a client of its
    own is bound to one issuer (:func:`_bound_issuer`). A sign-in reads the service's documents afresh,
    where a renewal uses the remembered ones. A record's own grant asks for its scopes again, and for its
    client where that may ask for them.
    """
    descriptor = flow.entry.descriptor
    redirect.validate_origin_allowed(flow.origin)
    flow_redirect_uri = oauth_client.validate_redirect_uri(redirect.callback_uri(flow.origin))
    granted = flow.record if flow.record is not None and flow.record.kind == "oauth" else None
    bound_issuer = await _bound_issuer(descriptor.id)
    resolved = await authorization.resolve_authorization(descriptor, bound_issuer=bound_issuer, fresh=True)
    enabled = set() if flow.record is None else set(flow.record.enabled_sub_services)
    scopes = authorization.requested_scopes(descriptor, sorted(enabled.union(flow.turned_on)), resolved, record=granted)
    client = await authorization.resolve_client(
        descriptor,
        resolved,
        redirect_uri=flow_redirect_uri,
        origin=flow.origin,
        scopes=scopes,
        record=granted,
    )

    verifier, challenge = oauth_client.generate_pkce_pair()
    flow_state = state.OAuthFlowState(
        **_shared_state(flow),
        requested_scopes=scopes,
        pkce_verifier=verifier,
        redirect_uri=flow_redirect_uri,
        issuer=resolved.issuer,
        resource=resolved.resource,
        client_id=client.client_id,
        iss_required=resolved.iss_parameter_supported,
    )
    await state.put(flow_state)

    authorize_url = oauth_client.build_authorize_url(
        descriptor=descriptor,
        resolved=resolved,
        client=client,
        scopes=scopes,
        state=state.encode(flow_id=flow_state.flow_id, origin=flow.origin),
        code_challenge=challenge,
        redirect_uri=flow_redirect_uri,
    )
    return StartConnectResult(flow_id=flow_state.flow_id, authorize_url=authorize_url)


async def _bound_issuer(connector_id: str) -> str | None:
    """The issuer a new login of a connector with a client of its own goes to; ``None`` for one with none.

    It is the vendor app's, wherever it stands in the server's list, or, of a custom connector, its
    record's: a client stored for a service the record no longer names is then not the login's.
    """
    of_client = await client_store.active_client_store().manual_issuer(connector_id)
    if of_client is None:
        return None
    record = await read_custom_connector(connector_id)
    if record is None or not isinstance(record.credential, OAuthCredential):
        return of_client
    return record.credential.issuer


async def start_external_flow(flow: Flow, values: Mapping[str, SecretStr]) -> StartConnectResult:
    """Persist the state of ``flow``'s ``external`` way, its ``values`` sealed in it, and build its page's URL.

    The origin is validated against the redirect allow-list first, as an ``oauth`` way's is. A
    connector with no ``exchange`` step to finish the flow is refused here.
    """
    redirect.validate_origin_allowed(flow.origin)
    exchange_step(flow.entry.descriptor.id)
    page = _page_address(flow)
    shared = _shared_state(flow)
    flow_id = shared["flow_id"]
    await state.put(state.ExternalFlowState(**shared, sealed_fields=state.seal_fields(flow_id, values)))
    query = urlencode(
        {
            "state": state.encode(flow_id=flow_id, origin=flow.origin),
            "operation": FlowOperation.CONNECT if flow.record is None else FlowOperation.RECONNECT,
        }
    )
    return StartConnectResult(flow_id=flow_id, authorize_url=f"{page}?{query}")


def _shared_state(flow: Flow) -> dict:
    """The fields a flow's state holds whatever its way's kind, under a new ``flow_id``."""
    return {
        "flow_id": str(uuid.uuid4()),
        "connector_id": flow.entry.descriptor.id,
        "owner": flow.owner,
        "way": flow.way.id,
        "enabled_sub_services": sorted(flow.turned_on),
        "return_url": flow.return_url,
        "operation": flow.operation,
        "reconnect_connection_id": None if flow.record is None else flow.record.connection_id,
        "ask": flow.ask,
    }


def _page_address(flow: Flow) -> str:
    """The absolute address of the page ``flow``'s way names, under the route base its item is mounted at."""
    page, source = flow.way.page, flow.entry.source
    if page is None:
        raise AssertionError("an external way names its page")
    if not isinstance(source, MarketplaceSource):
        raise TypeError("a page is a route of an installed item's")
    for route in route_registry.live_routes():
        if route.owner.item_name == source.item and route.mount_base is not None:
            return f"{flow.origin}{route.mount_base}/{page.lstrip('/')}"
    raise RuntimeError(
        f"no route of the item {source.item} is mounted, so the page of its way {flow.way.id} is not served"
    )
