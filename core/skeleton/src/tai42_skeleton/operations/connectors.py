"""Connector operations — ``/api/connectors/*``: the connectors a caller reaches, and a maker's acts on their own.

An installed item's connector is everyone's. A custom connector is an owned record: read by its owner and those it is
shared with, changed by its owner alone. Every operation takes a connector by its id or by its name. The custom
connectors' writes and the discovery refuse with the named 501 ``connectors-not-configured`` while the connector store
is not configured; the reads then answer the installed ones alone.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from tai42_contract.access_control import acting_principal
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.ownership import RecordDisabledError
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.connectors.custom import create as custom_create
from tai42_skeleton.connectors.custom import delete as custom_delete
from tai42_skeleton.connectors.custom import edit as custom_edit
from tai42_skeleton.connectors.custom.create import ConnectorCreate
from tai42_skeleton.connectors.custom.edit import ConnectorEdit
from tai42_skeleton.connectors.custom.ownership import rewrite_connector_ownership, stored_connector
from tai42_skeleton.connectors.custom.save import GivenCredential, discovered_credential, refused_as_bad_request
from tai42_skeleton.connectors.custom.validation import check_server_url
from tai42_skeleton.connectors.oauth.client_document import automatic_client_at
from tai42_skeleton.connectors.providers.registry import written_connector
from tai42_skeleton.operations.connector_discovery import discover_or_refuse, probe_or_refuse
from tai42_skeleton.operations.connector_store_gate import require_connector_store
from tai42_skeleton.operations.connector_views import connectors_view, one_connector_view, record_connector_view
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
)
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS, ShareRequest, ShareWith, share_record
from tai42_skeleton.operations.presets.versions import LEFT_OUT
from tai42_skeleton.operations.response_models.connectors import (
    ConnectorDeleteResult,
    ConnectorDiscoveryRequest,
    ConnectorDiscoveryView,
    ConnectorEditResult,
    ConnectorsView,
    ConnectorView,
    DiscoveredSignInView,
    OneConnectorView,
)

_SAVE_ERRORS = [
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    *OWNER_ACT_ERRORS,
]


# -- the reads --------------------------------------------------------------------------------------


@operation(summary="List the connectors", tags=["connectors"], response_model=ConnectorsView)
async def list_connectors() -> dict[str, Any]:
    """Every connector the caller reaches, and each a thing they may use holds, which is theirs to connect alone.

    With them the categories they group under, the types a custom connector is made of, and the callback addresses a
    sign-in client must allow.
    """
    return (await connectors_view()).model_dump(mode="json")


@operation(
    summary="Read one connector",
    tags=["connectors"],
    errors=[NotFoundError, NotSupportedError, RecordDisabledError],
    response_model=OneConnectorView,
)
async def get_connector(connector_id: str) -> dict[str, Any]:
    """One connector, by its id or its name, with the tools its servers listed.

    A custom one tells what its maker declared too. One a thing the caller may use holds, out of their own reach,
    tells what connecting it takes and nothing else.
    """
    view = await one_connector_view(await written_connector(connector_id, acting_principal()))
    return view.model_dump(mode="json")


# -- the maker's acts -------------------------------------------------------------------------------


@operation(
    summary="Discover the sign-in of a server",
    tags=["connectors"],
    errors=[BadRequestError, NotSupportedError],
    request_model=ConnectorDiscoveryRequest,
    response_model=ConnectorDiscoveryView,
)
async def discover_connector(url: str) -> dict[str, Any]:
    """Ask the MCP server at ``url`` once, with no credential, for its name and the sign-in it publishes."""
    require_connector_store()
    with refused_as_bad_request():
        check_server_url("url", url)
    probe = await probe_or_refuse(url)
    sign_in = None
    if probe.resource is not None:
        found = discovered_credential(await discover_or_refuse(url, resource=probe.resource))
        sign_in = DiscoveredSignInView(
            issuer=found.issuer,
            resource=found.resource,
            scopes=found.scopes,
            automatic_client=automatic_client_at(found),
        )
    return ConnectorDiscoveryView(sign_in=sign_in, name_hint=probe.name or urlsplit(url).hostname or url).model_dump(
        mode="json"
    )


@operation(
    summary="Create a connector",
    tags=["connectors"],
    errors=_SAVE_ERRORS,
    request_model=ConnectorCreate,
    response_model=ConnectorView,
)
async def create_connector(
    name: str,
    display_name: str,
    type: str,  # noqa: A002 - the field's name in a connector's declaration
    definition: dict[str, Any],
    credential: GivenCredential,
    description: str = "",
    category: str = "other",
    sandbox_profile: str | None = None,
    runs_as: str | None = None,
    session_ttl_seconds: int | None = None,
    share_with: ShareWith | None = None,
) -> dict[str, Any]:
    """Create a custom connector of ``type``, the caller's own, private or shared with ``share_with``.

    ``name`` is the prefix its tools are served under. ``definition`` holds the type's fields; ``credential`` is what a
    person gives to connect. ``session_ttl_seconds`` is how long a connection made with it lives without being used;
    without one the installation's value applies.
    """
    given = ConnectorCreate.model_validate(
        {
            "name": name,
            "display_name": display_name,
            "description": description,
            "category": category,
            "type": type,
            "sandbox_profile": sandbox_profile,
            "runs_as": runs_as,
            "session_ttl_seconds": session_ttl_seconds,
            "definition": definition,
            "credential": credential,
            "with": share_with,
        }
    )
    return (await record_connector_view(await custom_create.create_connector(given))).model_dump(mode="json")


@operation(
    summary="Edit a connector",
    tags=["connectors"],
    destructive=True,
    errors=_SAVE_ERRORS,
    request_model=ConnectorEdit,
    response_model=ConnectorEditResult,
)
async def edit_connector(
    connector_id: str,
    name: str | None = None,
    display_name: str | None = None,
    description: str | None = None,
    category: str | None = None,
    sandbox_profile: str | None = LEFT_OUT,
    runs_as: str | None = LEFT_OUT,
    session_ttl_seconds: int | None = LEFT_OUT,
    definition: dict[str, Any] | None = None,
    credential: GivenCredential | None = None,
    exclude_tools: list[str] | None = None,
) -> dict[str, Any]:
    """Change a custom connector, its owner's act; a field left out is kept, a ``name`` given renames it.

    ``sandbox_profile``, ``runs_as`` and ``session_ttl_seconds`` given as null are taken off. ``exclude_tools`` are the
    tools not offered, by the server's own names, empty to offer every one. An edit of what a person's credential was
    given for ends the connections made with it; the answer counts them.
    """
    given = ConnectorEdit.model_validate(
        without_unset(
            {
                "name": name,
                "display_name": display_name,
                "description": description,
                "category": category,
                "sandbox_profile": sandbox_profile,
                "runs_as": runs_as,
                "session_ttl_seconds": session_ttl_seconds,
                "definition": definition,
                "credential": credential,
                "exclude_tools": exclude_tools,
            }
        )
    )
    edited = await custom_edit.edit_connector(await written_connector(connector_id, acting_principal()), given)
    return ConnectorEditResult(
        connector=await record_connector_view(edited.record), revoked_connections=edited.revoked_connections
    ).model_dump(mode="json")


@operation(
    summary="Delete a connector",
    tags=["connectors"],
    destructive=True,
    errors=[ConflictError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=ConnectorDeleteResult,
)
async def delete_connector(connector_id: str) -> dict[str, Any]:
    """Delete a custom connector with everything made under it, its owner's act.

    The answer counts the connections it ended.
    """
    require_connector_store()
    ended = await custom_delete.delete_connector(await written_connector(connector_id, acting_principal()))
    return ConnectorDeleteResult(revoked_connections=ended).model_dump(mode="json")


async def _share(connector_id: str, share_with: ShareWith | None) -> dict[str, Any]:
    require_connector_store()
    connector_id = await written_connector(connector_id, acting_principal())
    await share_record(
        CUSTOM_CONNECTOR_KIND,
        connector_id,
        share_with,
        read=lambda: stored_connector(connector_id),
        write=lambda record: rewrite_connector_ownership(record, record),
    )
    return (await record_connector_view(await stored_connector(connector_id))).model_dump(mode="json")


@operation(
    summary="Share a connector",
    tags=["connectors"],
    errors=[BadRequestError, ForbiddenError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=ConnectorView,
)
async def share_connector(connector_id: str, share_with: ShareWith) -> dict[str, Any]:
    """Share a custom connector with named principals, or with ``*``, the whole deployment; its owner's act."""
    return await _share(connector_id, share_with)


@operation(
    summary="Unshare a connector",
    tags=["connectors"],
    errors=[BadRequestError, ForbiddenError, NotFoundError, NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=ConnectorView,
)
async def unshare_connector(connector_id: str) -> dict[str, Any]:
    """Make a shared custom connector private to its owner again; its owner's act."""
    return await _share(connector_id, None)
