"""Finish a connection from the redirect that ends its flow.

An ``oauth`` way's code is exchanged at its sign-in service, an ``external`` way's by the connector's
``exchange`` step; then the connection is made, or re-made on the record a reconnect or a consent
names. The write is the owner's: a new connection's under its owner's standing, a re-made one's under
the record's lock and its owner's standing, so a principal's end and the callback never both write
one connection. The exchange runs before the write and the revocation of a fresh grant no record
holds after it, neither under a lock.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pydantic import SecretStr
from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionFacts, ConnectionRecord
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.service import CompleteConnectResult, ConnectionConflictError, FlowOperation
from tai42_contract.connectors.steps import Account, StepRefusal
from tai42_contract.ownership import OwnerEndedError, OwnershipAct

from tai42_skeleton.connectors.connection_steps import exchange_step
from tai42_skeleton.connectors.oauth import authorization, state
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.discovery import same_issuer
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, usable_connector
from tai42_skeleton.connectors.service import connection_service as _svc
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError
from tai42_skeleton.ownership import owned_writes, owners_write

from .connect_ask import complete_connect_ask
from .listing import list_the_acts_entries
from .making import Credential, StepRefusedError, make_record, remake
from .persist import persist_claiming_its_slot, second_connection_text

logger = logging.getLogger(__name__)

FLOW_GONE = "this sign-in is no longer valid: start again"

LetGoOfFreshGrant = Callable[[], Awaitable[None]]


async def complete_connect(
    *,
    flow_id: str,
    code: str | None,
    iss: str | None = None,
    error: str | None = None,
    extras: dict[str, str] | None = None,
) -> CompleteConnectResult:
    """Finish a flow from its redirect: exchange the code, write the record, complete the flow's ask.

    The flow record is single-use and is consumed first. Before ``error`` or ``code`` is acted on,
    the redirect's ``iss`` is checked against the issuer an ``oauth`` login was started with (a
    mismatch raises :class:`~tai42_skeleton.connectors.oauth.authorization.OAuthIssuerMismatchError`);
    an accepted ``error`` raises ``OAuthAuthorizationCancelledError``. The connector is read in the
    reach of the flow's owner. Once the record is written, the entries of the sub-services it enables
    are listed with it (:func:`list_the_acts_entries`), and the connect ask the flow names is
    completed with it (:func:`complete_connect_ask`), its outcome on the result.
    """
    flow = await state.get_and_delete(flow_id)
    if flow is None:
        raise oauth_client.OAuthError(FLOW_GONE)
    if isinstance(flow, state.OAuthFlowState):
        authorization.check_redirect_issuer(recorded_issuer=flow.issuer, iss_required=flow.iss_required, iss=iss)
    if error is not None:
        # The provider's error text is neither acted on nor echoed: only its presence.
        raise authorization.OAuthAuthorizationCancelledError("the authorization server reported an error")
    if not code:
        raise oauth_client.OAuthError("the authorization response carries no code")

    entry = await usable_connector(flow.connector_id, flow.owner)
    if isinstance(flow, state.OAuthFlowState):
        credential, let_go = await _signed_in(entry, flow, code)
    else:
        # The connector's plugin made this credential and no step of its is run for one never written.
        credential, let_go = await _exchanged(entry, flow, code, extras or {}), _nothing_to_let_go
    record = await _written(entry, flow, credential, let_go)
    await list_the_acts_entries(record, entry)
    return CompleteConnectResult(
        connection_id=record.connection_id,
        return_url=flow.return_url,
        operation=flow.operation,
        ask_outcome=await complete_connect_ask(record, flow.ask),
    )


async def _nothing_to_let_go() -> None:
    return None


# -- the exchange ------------------------------------------------------------


async def _exchanged(
    entry: ConnectorEntry, flow: state.ExternalFlowState, code: str, extras: Mapping[str, str]
) -> Credential:
    """The credential the connector's ``exchange`` step makes of what the way's page ended the flow with.

    Its own fields are kept beside the values the person filled. A refusal is the flow's failure, in
    the step's words.
    """
    values = flow.fields()
    account = None
    if flow.reconnect_connection_id is not None:
        facts = (await _svc.load_connection(flow.reconnect_connection_id, durable=True)).facts
        account = Account(identity=facts.account_identity, details=facts.details)
    try:
        yielded = await exchange_step(entry.descriptor.id)(code, extras, values, account)
    except StepRefusal as refusal:
        raise oauth_client.OAuthError(refusal.text) from refusal
    return Credential(
        way=flow.way,
        kind="external",
        account=yielded.account,
        access_token=yielded.access_token,
        expires_at=yielded.expires_at,
        config_values={**values, **yielded.fields},
    )


async def _signed_in(
    entry: ConnectorEntry, flow: state.OAuthFlowState, code: str
) -> tuple[Credential, LetGoOfFreshGrant]:
    """The grant the sign-in service answers the login's ``code`` with, and how to let go of it unwritten.

    The token-exchange ``redirect_uri`` is the one stored at authorize-start (byte-identical per
    RFC 6749), and the login's recorded issuer, resource and client are the truth for this exchange:
    when the connector's authorization now resolves to another issuer or resource the completion
    fails before any token request.
    """
    descriptor = entry.descriptor
    # Defence in depth: re-validate the stored redirect_uri against the allow-list
    # at the token exchange, not only at authorize-start, so a redirect_uri that
    # fell off the allow-list since authorize-start cannot drive an exchange.
    oauth_client.validate_redirect_uri(flow.redirect_uri)

    resolved = await authorization.resolve_authorization(descriptor, bound_issuer=flow.issuer)
    if not same_issuer(flow.issuer, resolved.issuer):
        raise oauth_client.OAuthError(
            f"connector {descriptor.id!r} now resolves to issuer {resolved.issuer!r}; "
            f"the login was started with {flow.issuer!r}"
        )
    if resolved.resource != flow.resource:
        raise oauth_client.OAuthError(
            f"connector {descriptor.id!r} now resolves to resource {resolved.resource!r}; "
            f"the login was started for {flow.resource!r}"
        )
    client = await authorization.resolve_client(
        descriptor, resolved, redirect_uri=flow.redirect_uri, client_id=flow.client_id
    )
    answer = await _exchange(descriptor=descriptor, resolved=resolved, client=client, code=code, flow=flow)
    claims = _id_token_claims(answer.raw)
    identity, email = _text_claim(claims, "sub"), _text_claim(claims, "email")
    credential = Credential(
        way=flow.way,
        kind="oauth",
        account=Account(identity=identity, details={} if email is None else {"email": email}),
        access_token=SecretStr(answer.access_token),
        refresh_token=SecretStr(answer.refresh_token) if answer.refresh_token else None,
        expires_at=answer.expires_at,
        # A provider that omits ``scope`` on the exchange granted exactly what this flow requested.
        granted_scopes=list(answer.granted_scopes or flow.requested_scopes),
        grant=authorization.grant_for(resolved, client),
    )

    async def let_go() -> None:
        await _revoke_fresh_grant(descriptor, resolved, client, answer)

    return credential, let_go


async def _exchange(
    *,
    descriptor: ConnectorDescriptor,
    resolved: authorization.ResolvedAuthorization,
    client: authorization.ResolvedClient,
    code: str,
    flow: state.OAuthFlowState,
) -> oauth_client.TokenResponse:
    """Exchange the login's code; a dynamic client the server answers ``invalid_client`` is marked dead first.

    The registration is gone, so the user's next attempt registers a new client. A manual client
    is never marked: an administrator corrects it. A declared sign-in's first connect must return a
    refresh token; a discovered one's server may issue none, and a re-made connection may keep its own.
    """
    try:
        return await oauth_client.exchange_code(
            descriptor=descriptor,
            resolved=resolved,
            client=client,
            code=code,
            code_verifier=flow.pkce_verifier,
            redirect_uri=flow.redirect_uri,
            resource=flow.resource,
            require_refresh_token=flow.operation is FlowOperation.CONNECT and not descriptor.is_discovered,
        )
    except oauth_client.CodeExchangeFailedError as exc:
        if exc.error_code == "invalid_client" and client.source == "dynamic" and client.client_row_id is not None:
            await client_store.active_client_store().mark_dead(client.client_row_id)
            logger.warning(
                "connectors: the authorization server refused the dynamic client of connector %s; marked it dead",
                descriptor.id,
            )
        raise


async def _revoke_fresh_grant(
    descriptor: ConnectorDescriptor,
    resolved: authorization.ResolvedAuthorization,
    client: authorization.ResolvedClient,
    answer: oauth_client.TokenResponse,
) -> None:
    """Best-effort revoke at the vendor of a brand-new grant no record holds, its write refused after the exchange.

    Revokes at the login's own authorization server with the login's own client (there is no stored
    record to read): the refresh token when the answer carried one, else the access token. Logged,
    never raises, never masks the caller's original error.
    """
    token = answer.refresh_token or answer.access_token
    try:
        outcome = await oauth_client.revoke(descriptor=descriptor, resolved=resolved, client=client, token=token)
        logger.warning(
            "connectors: revoked orphaned fresh grant for connector %s (outcome=%s)",
            descriptor.id,
            outcome.outcome,
        )
    except Exception:
        logger.warning(
            "connectors: best-effort revoke of orphaned fresh grant for connector %s raised",
            descriptor.id,
            exc_info=True,
        )


def _id_token_claims(answer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The claims of the answer's id token; none where it carries no token, or one that does not parse.

    Read WITHOUT signature verification: it was just returned over the TLS channel this side opened,
    which is enough to name the account and decides no access.
    """
    id_token = answer.get("id_token")
    if not id_token:
        return {}
    try:
        _header, payload, _signature = id_token.split(".")
        return dict(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))
    except Exception:
        logger.warning("connectors: the id token of a sign-in does not parse; its account is unnamed", exc_info=True)
        return {}


def _text_claim(claims: Mapping[str, Any], name: str) -> str | None:
    value = claims.get(name)
    return value if isinstance(value, str) and value else None


# -- the write ---------------------------------------------------------------


async def _written(
    entry: ConnectorEntry, flow: state.FlowState, credential: Credential, let_go: LetGoOfFreshGrant
) -> ConnectionRecord:
    """The connection the flow makes or re-makes, written; a refused write lets go of a fresh grant no record holds."""
    if flow.operation is FlowOperation.CONNECT:
        return await _written_new(entry, flow, credential, let_go)
    if flow.reconnect_connection_id is None:
        raise oauth_client.OAuthError(f"flow operation {flow.operation} requires reconnect_connection_id")
    return await _written_over(entry, flow, flow.reconnect_connection_id, credential, let_go)


async def _written_new(
    entry: ConnectorEntry, flow: state.FlowState, credential: Credential, let_go: LetGoOfFreshGrant
) -> ConnectionRecord:
    """Write the new connection, its owner's create; an owner that ended since the start is refused."""
    refusal = second_connection_text(entry.descriptor.noun.one, entry.display_name)
    try:
        record = await make_record(entry, credential, owner=flow.owner, enabled_sub_services=flow.enabled_sub_services)
        async with owned_writes(CONNECTION_KIND, (flow.owner,)):
            await persist_claiming_its_slot(record, refusal)
    except Exception:
        # The grant is new and no record holds it, whatever refused the write.
        await let_go()
        raise
    return record


async def _written_over(
    entry: ConnectorEntry,
    flow: state.FlowState,
    connection_id: str,
    credential: Credential,
    let_go: LetGoOfFreshGrant,
) -> ConnectionRecord:
    """Re-make the connection ``connection_id``, its owner's edit, with the sub-services the flow turns on.

    The connection is read, the edit asked of the one ownership check and its owner's standing read
    under the record's lock, then written under the connection lock; an owner that ended, or a
    record passed to another owner, since the start raises their refusal, nothing written. The fresh
    grant is let go of, the locks released, where the act is refused or no usable record is left to
    hold it: the record gone, or its owner ended and it private. Where the record stands otherwise
    nothing is: the vendor may count the fresh grant and the one the record holds as one.
    """
    read_facts: ConnectionFacts | None = None

    async def read() -> ConnectionFacts:
        nonlocal read_facts
        read_facts = (await _svc.load_connection(connection_id, durable=True)).facts
        return read_facts

    try:
        async with owners_write(CONNECTION_KIND, connection_id, OwnershipAct.EDIT, read=read):
            return await remake(entry, connection_id, credential, turned_on=flow.enabled_sub_services)
    except (ConnectionConflictError, StepRefusedError, ConnectionNotFoundError):
        await let_go()
        raise
    except OwnerEndedError:
        if read_facts is not None and not read_facts.shared:
            await let_go()
        raise
