"""Start an OAuth authorize flow: persist the signed :class:`OAuthFlowState` and build the authorize URL."""

from __future__ import annotations

import uuid

from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay
from tai42_contract.connectors.service import StartConnectResult

from tai42_skeleton.connectors.oauth import authorization, redirect, state
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.store import client_store


async def _start_flow(
    *,
    descriptor: ConnectorDescriptor,
    way: ConnectorWay,
    owner: str,
    enabled_sub_services: list[str],
    return_url: str,
    origin: str,
    operation: state.FlowOperation,
    reconnect_connection_id: str | None,
    record: ConnectionRecord | None = None,
    ask: str | None = None,
) -> StartConnectResult:
    """Persist an OAuthFlowState and build the authorize URL of ``way``'s sign-in.

    ``state`` is a signed envelope carrying the single-use ``flow_id`` (CSRF guard) and ``origin``
    — this deployment's own origin. The origin and the flow's redirect URI (this deployment's own
    callback) are validated against the redirect allow-list before anything is discovered or
    stored, so a spoofed ``Origin`` header cannot mint a deployment-signed state pointing off-list.
    The authorization and the client are resolved before the flow record is written, which records
    the issuer of the validated metadata; a discovered sign-in is bound to the issuer of the
    connector's vendor app when it has one. ``record`` is the connection a reconnect or toggle
    re-consents; ``ask`` the connect ask the completion answers.
    """
    redirect.validate_origin_allowed(origin)
    flow_redirect_uri = oauth_client.validate_redirect_uri(redirect.callback_uri(origin))
    # The vendor app keeps receiving its connector's new logins while the server lists the app's
    # issuer, wherever it stands in the server's list.
    bound_issuer = await client_store.active_client_store().manual_issuer(descriptor.id)
    resolved = await authorization.resolve_authorization(descriptor, bound_issuer=bound_issuer)
    client = await authorization.resolve_client(descriptor, resolved, redirect_uri=flow_redirect_uri, origin=origin)
    scopes = authorization.requested_scopes(descriptor, enabled_sub_services, resolved, record=record)

    verifier, challenge = oauth_client.generate_pkce_pair()
    flow_id = str(uuid.uuid4())
    flow_state = state.OAuthFlowState(
        flow_id=flow_id,
        connector_id=descriptor.id,
        owner=owner,
        way=way.id,
        requested_scopes=scopes,
        enabled_sub_services=list(enabled_sub_services),
        pkce_verifier=verifier,
        return_url=return_url,
        redirect_uri=flow_redirect_uri,
        operation=operation,
        reconnect_connection_id=reconnect_connection_id,
        issuer=resolved.issuer,
        resource=resolved.resource,
        client_id=client.client_id,
        iss_required=resolved.iss_parameter_supported,
        ask=ask,
    )
    await state.put(flow_state)

    authorize_url = oauth_client.build_authorize_url(
        descriptor=descriptor,
        resolved=resolved,
        client=client,
        scopes=scopes,
        state=state.encode(flow_id=flow_id, origin=origin),
        code_challenge=challenge,
        redirect_uri=flow_redirect_uri,
    )
    return StartConnectResult(flow_id=flow_id, authorize_url=authorize_url)
