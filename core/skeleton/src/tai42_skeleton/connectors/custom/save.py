"""What a create and an edit of a custom connector share: what a maker gives, and the checks before the write.

Each step answers what the write stores or raises the refusal its caller reads; none of them writes.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any, Final, Literal, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr
from tai42_contract.chosen_name import chosen_name_refusal
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.connectors.types import (
    CUSTOM_CONNECTOR_KIND,
    ConnectorType,
    CustomConnectorRecord,
    CustomCredential,
    FormCredential,
    NoCredential,
    OAuthCredential,
)
from tai42_contract.manifest import MCPServerOwnSettings
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError
from tai42_contract.variables import VARIABLE_KIND

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.command_server.asking import CommandServer
from tai42_skeleton.connectors.command_server.offer import command_server_refusal
from tai42_skeleton.connectors.command_server.server_save import ListedServer, SaveStepFailedError, prepare_and_list
from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.custom.record import names_by_field, names_held
from tai42_skeleton.connectors.custom.validation import check_type_fields, validated_declaration
from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.managed_listing import mounted_title
from tai42_skeleton.connectors.oauth.client import ClientAuthMethod
from tai42_skeleton.connectors.oauth.discovery import DiscoveredAuthorization
from tai42_skeleton.connectors.providers.registry import connectors_in_reach
from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.operations._authority import assert_runs_as_bindable, resolve_caller
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.connector_discovery import discover_or_refuse
from tai42_skeleton.operations.connector_store_gate import connector_store_refusals
from tai42_skeleton.operations.connector_vendor_app import client_method
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.presets.taken_name import refuse_taken_name
from tai42_skeleton.ownership.check import check_principal_acts
from tai42_skeleton.sandbox_profiles.pointer import refuse_sandbox_profile
from tai42_skeleton.variables.store import read_variables
from tai42_skeleton.versioning.transaction import PgTransaction

_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_NOUN: Final = CUSTOM_CONNECTOR_KIND.noun.one


# -- what a maker gives ----------------------------------------------------------------------------


class GivenClient(BaseModel):
    """The client the maker registered at the server's sign-in service."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1)
    client_secret: SecretStr | None = None
    token_endpoint_auth_method: ClientAuthMethod | None = None


class GivenOAuth(BaseModel):
    """A person signs in; the sign-in itself is discovered from the server."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["oauth"] = "oauth"
    client: GivenClient | None = None


def _client_with_oauth_alone(value: object) -> object:
    if isinstance(value, Mapping) and value.get("client") is not None and value.get("kind") != "oauth":
        raise ValueError("client is given with an oauth credential alone")
    return value


#: The credential as a maker declares it.
GivenCredential = Annotated[
    Annotated[NoCredential | GivenOAuth | FormCredential, Field(discriminator="kind")],
    BeforeValidator(_client_with_oauth_alone),
]


# -- the record ------------------------------------------------------------------------------------


@contextmanager
def refused_as_bad_request() -> Iterator[None]:
    """Answer a declaration's ``ValueError`` as a ``400`` with its text."""
    try:
        yield
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc


async def check_new_name(name: str) -> None:
    """Refuse a typed ``name`` that no connector may have, or that is taken."""
    if _NAME.fullmatch(name) is None:
        raise BadRequestError(f"{_NOUN} name {name} must match ^{_NAME.pattern}$")
    refusal = chosen_name_refusal(_NOUN, name)
    if refusal is not None:
        raise BadRequestError(refusal)
    await refuse_taken_name(name)


def declared_record(fields: Mapping[str, Any]) -> tuple[CustomConnectorRecord, ConnectorDescriptor]:
    """The record ``fields`` make and what it compiles to, once its type has validated it."""
    record = validate_body(CustomConnectorRecord, dict(fields), _NOUN)
    with refused_as_bad_request():
        return record, validated_declaration(record)


async def saved_record(
    fields: Mapping[str, Any], connector_type: ConnectorType
) -> tuple[CustomConnectorRecord, ConnectorDescriptor]:
    """:func:`declared_record` of ``fields``, once every name they hold is one the record's owner may give it."""
    runs_as = fields.get("runs_as")
    with refused_as_bad_request():
        check_type_fields(
            fields["name"], connector_type, sandbox_profile=fields.get("sandbox_profile"), runs_as=runs_as
        )
    fingerprint = None
    if runs_as is not None:
        fingerprint = await assert_runs_as_bindable(await resolve_caller(), _NOUN, runs_as, owner=fields["owner"])
    record, descriptor = declared_record({**fields, "runs_as_fingerprint": fingerprint})
    await _check_names_held(record, connector_type)
    return record, descriptor


async def _check_connectors_held(record: CustomConnectorRecord, connector_type: ConnectorType) -> None:
    held = names_by_field(record, connector_type, "connectors")
    if not held:
        return
    in_reach = await connectors_in_reach(record.owner)
    for field, connector_id in held:
        entry = in_reach.get(connector_id)
        if entry is None:
            raise BadRequestError(str(ConnectorOutOfReachError(connector_id)))
        if entry.cardinality != "one":
            raise BadRequestError(
                f"{field}: {entry.display_name} holds several accounts per person and cannot be used by code"
            )


async def _check_variables_in_reach(names: Sequence[str], owner: str) -> None:
    stored = await read_variables(names)
    held = [(name, stored[name].record) for name in names if name in stored]
    try:
        await check_principal_acts(owner, held, OwnershipAct.READ)
    except (RecordOutOfReachError, RecordDisabledError) as exc:
        raise BadRequestError(str(exc)) from exc
    for name in names:
        if name not in stored:
            raise BadRequestError(str(RecordOutOfReachError(VARIABLE_KIND, name)))


async def _check_names_held(record: CustomConnectorRecord, connector_type: ConnectorType) -> None:
    """Refuse a sandbox profile, a connector or a variable ``record`` names that its owner does not reach.

    A connector a person may hold several connections to is refused too.
    """
    if record.sandbox_profile is not None:
        await refuse_sandbox_profile(record.sandbox_profile, record.owner)
    await _check_connectors_held(record, connector_type)
    if variables := names_held(record, connector_type, "variables"):
        await _check_variables_in_reach(variables, record.owner)


# -- the credential --------------------------------------------------------------------------------


class SignInClient(BaseModel):
    """The maker's client as the sealed client store takes it, bound to the sign-in service ``issuer``."""

    model_config = ConfigDict(frozen=True)

    issuer: str
    client_id: str
    client_secret: SecretStr | None
    auth_method: ClientAuthMethod

    async def store(self, connector_id: str, conn: Any) -> None:
        """Store the client whole as ``connector_id``'s own, on ``conn``'s transaction."""
        secret = None if self.client_secret is None else self.client_secret.get_secret_value()
        with connector_store_refusals():
            await client_store.active_client_store().put_manual(
                connector_id, self.issuer, self.client_id, secret, self.auth_method, conn=conn
            )


def server_url(connector_type: ConnectorType, definition: Mapping[str, Any]) -> str:
    """The address in ``definition`` a sign-in is discovered from."""
    return next(definition[field.field] for field in connector_type.definition if field.kind == "url")


def discovered_credential(found: DiscoveredAuthorization) -> OAuthCredential:
    """The credential a record keeps for the sign-in ``found``."""
    return OAuthCredential(
        issuer=found.issuer,
        resource=found.resource,
        scopes=list(found.challenge_scopes or found.scopes_supported),
        registration_published=found.registration_endpoint is not None,
        client_document_accepted=found.client_id_document_supported,
    )


async def declared_credential(
    given: NoCredential | GivenOAuth | FormCredential, url: str | None, *, standing: OAuthCredential | None = None
) -> tuple[CustomCredential, SignInClient | None]:
    """The credential a record keeps for ``given``, and the client given with it.

    A sign-in is discovered from ``url``, but where ``standing``, the one already discovered from it, is
    kept; a client's service is asked for the methods it takes either way.
    """
    if not isinstance(given, GivenOAuth):
        return given, None
    if standing is not None and given.client is None:
        return standing, None
    if url is None:
        raise RuntimeError("a sign-in is declared by a type that names no server address")
    found = await discover_or_refuse(url, bound_issuer=None if standing is None else standing.issuer)
    credential = discovered_credential(found) if standing is None else standing
    if given.client is None:
        return credential, None
    secret = given.client.client_secret or None
    method = client_method(
        given.client.token_endpoint_auth_method, secret is not None, found.token_endpoint_auth_methods_supported
    )
    return credential, SignInClient(
        issuer=credential.issuer, client_id=given.client.client_id, client_secret=secret, auth_method=method
    )


# -- the write -----------------------------------------------------------------------------------


async def refuse_where_not_offered(connector_type: ConnectorType) -> None:
    """Refuse a server of ``connector_type`` where the deployment does not run its launch."""
    refusal = await command_server_refusal() if connector_type.launch == "sandbox" else None
    if refusal is not None:
        raise BadRequestError(refusal)


async def listed_at_the_save(
    record: CustomConnectorRecord, descriptor: ConnectorDescriptor, own: MCPServerOwnSettings | None
) -> ListedServer:
    """Prepare, start and list the server ``record`` declares, in its owner's session; a failed step is a ``400``.

    ``own`` holds the server's own timeouts, ``None`` for a server with nothing stored yet.
    """
    settings = entry_settings(own)
    server = CommandServer(
        title=mounted_title(descriptor, SUB_SERVICE_ID),
        connector_id=record.connector_id,
        type_id=record.type,
        display_name=record.display_name,
        owner=record.owner,
        launch=resolve_mcp_server(descriptor, SUB_SERVICE_ID),
        profile=record.sandbox_profile,
        call_timeout_seconds=settings.call_timeout_seconds,
        probe_timeout_seconds=settings.probe_timeout_seconds,
    )
    try:
        return await prepare_and_list(server)
    except SaveStepFailedError as exc:
        raise BadRequestError(f"{record.display_name} did not start: {exc}") from exc


@asynccontextmanager
async def record_transaction() -> AsyncIterator[PgTransaction]:
    """One transaction of the store the tools' overlay is written in; the plain writes run on its ``conn``."""
    async with instance.app.versioning.store.transaction() as tx:
        yield cast("PgTransaction", tx)


__all__ = [
    "GivenClient",
    "GivenCredential",
    "GivenOAuth",
    "SignInClient",
    "check_new_name",
    "declared_credential",
    "declared_record",
    "discovered_credential",
    "listed_at_the_save",
    "record_transaction",
    "refuse_where_not_offered",
    "refused_as_bad_request",
    "saved_record",
    "server_url",
]
