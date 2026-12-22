"""The marketplace's acts on an MCP server's address: its look-up, and the spec of the item an install creates.

``POST /api/marketplace/discover`` looks an address up and persists nothing. An install from an
address (``POST /api/marketplace/install`` and its preview with ``address``) creates one
``mcp-server`` item with its connector: :func:`address_install_spec` looks the address up and builds
the item's one-item spec, the install refusing a field of the by-ref form beside it.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.connectors.models import DiscoveredServerView
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.marketplace import address_items
from tai42_skeleton.operations import BadRequestError, NotSupportedError, operation
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.connector_discovery import (
    checked_address,
    discover_or_refuse,
    document_client,
    redirect_uri_for,
    require_connector_store,
)

#: The fields an install by ref takes, and those an install from an address takes.
REF_FIELDS = ("version", "env", "secret_keys", "route_mounts", "accept_public_routes")
ADDRESS_FIELDS = ("name", "display_name", "description", "icon_url", "category", "scopes")


class MarketplaceDiscover(BaseModel):
    """Look up the MCP server at ``address`` before any install."""

    model_config = ConfigDict(extra="forbid")

    address: str = Field(description="The MCP server's address.")


def refuse_a_mixed_install(*, ref: str | None, address: str | None, given: dict[str, Any]) -> None:
    """Refuse an install body naming not exactly one of ``ref`` and ``address``, or a field of the other form.

    ``given`` maps each optional field to its value as the body carries it (``None``, ``False`` or
    empty where it does not).
    """
    if (ref is None) == (address is None):
        raise BadRequestError("give exactly one of ref or address")
    form, foreign = ("ref", ADDRESS_FIELDS) if ref is not None else ("address", REF_FIELDS)
    for field in foreign:
        if given.get(field):
            raise BadRequestError(f"{field} is not taken with {form}")


async def address_install_spec(
    address: str,
    *,
    name: str | None,
    display_name: str | None,
    description: str | None,
    icon_url: str | None,
    category: str | None,
    scopes: list[str] | None,
) -> tuple[str, PluginSpec]:
    """The name and the one-item spec of the item an install from ``address`` creates.

    The address is checked and looked up first (a failed look-up is a ``400`` naming the step); the
    name is ``name`` or a free one suggested from the host; a category that is not seeded is a
    ``400``.
    """
    require_connector_store()
    url = checked_address(address)
    found = await discover_or_refuse(url)
    manifest_document = ConfigService.from_app().read_manifest_document()
    chosen = name or address_items.suggest_name(url, await address_items.taken_names(manifest_document))
    try:
        document = address_items.address_spec_document(
            url,
            found,
            name=chosen,
            display_name=display_name,
            description=description or "",
            icon_url=icon_url,
            category=category,
            scopes=list(scopes or []),
        )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    return chosen, validate_body(PluginSpec, document, "address install spec")


@operation(
    summary="Look up an MCP server's sign-in by its address",
    tags=["marketplace"],
    errors=[BadRequestError, NotSupportedError],
    request_model=MarketplaceDiscover,
    response_model=DiscoveredServerView,
)
async def marketplace_discover(address: str, origin: str | None = None) -> dict[str, Any]:
    """Look up the sign-in of the MCP server at ``address``; persists nothing.

    ``origin`` is the deployment origin a sign-in would start from: it decides the callback address
    an app registered by hand must allow and whether this deployment's client-identity document can
    serve the login.
    """
    require_connector_store()
    url = checked_address(address)
    found = await discover_or_refuse(url)
    manifest_document = ConfigService.from_app().read_manifest_document()
    registration_supported = found.registration_endpoint is not None
    return DiscoveredServerView(
        url=url,
        resource=found.resource,
        resource_name=found.resource_name,
        issuer=found.issuer,
        authorization_servers=list(found.authorization_servers),
        registration_supported=registration_supported,
        automatic_client=registration_supported or document_client(found, origin),
        scopes_supported=list(found.scopes_supported),
        suggested_id=address_items.suggest_name(url, await address_items.taken_names(manifest_document)),
        suggested_display_name=address_items.suggested_display_name(url, found),
        redirect_uri=redirect_uri_for(origin),
    ).model_dump(mode="json")
