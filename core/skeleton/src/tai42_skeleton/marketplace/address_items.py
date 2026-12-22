"""An item created from an MCP server's address: the address check, the suggested name, and its spec.

The install from an address (``POST /api/marketplace/install`` with ``address``) creates one
installed plugin of one ``mcp-server`` item that ships a connector: one ``oauth`` way whose sign-in
is discovered from the server, and one sub-service on the server's address. Its connector's ``id``
is the install's ``name``. A name is free only when nothing is stored under it — no installed item
ships that connector, no connection record (live or lapsed), no client row — so a new item never
inherits a connection or a credential made under a departed one.
"""

from __future__ import annotations

import re
from collections.abc import Container, Mapping
from typing import Any
from urllib.parse import urlsplit

from tai42_contract.connectors.providers import (
    ConnectorWay,
    OAuthSignIn,
    WayCredential,
)
from tai42_contract.plugins import PluginItemKind
from tai42_contract.urls import is_loopback_host

from tai42_skeleton.connectors.oauth.discovery import DiscoveredAuthorization
from tai42_skeleton.connectors.providers.registry import SEED_CATEGORY_IDS
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.marketplace.connector_rules import installed_connector_ids

#: The longest name the suggestion produces.
SUGGESTED_ID_MAX = 64

#: The single sub-service of a provider added by its address.
SUB_SERVICE_ID = "default"

#: The category of a provider added without one.
DEFAULT_CATEGORY = "other"

#: The namespace, version and license of the spec an install from an address records.
ADDRESS_NAMESPACE = "address"
ADDRESS_VERSION = "0"
ADDRESS_LICENSE = "NOASSERTION"

#: The way an item created from an address connects: the sign-in its server lists.
SIGN_IN_WAY = ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=OAuthSignIn()))

_NOT_SLUG = re.compile(r"[^a-z0-9]+")


# -- the address ---------------------------------------------------------------------------------


def check_server_url(url: str) -> str:
    """Return ``url`` when it may be looked up and added, else raise ``ValueError`` naming why.

    An ``https`` URL, or ``http`` on a loopback host, with a host, no embedded credentials, no
    fragment and no whitespace or control character.
    """
    if any(ch.isspace() or not ch.isprintable() for ch in url):
        raise ValueError("the server address must be one line with no whitespace or control characters")
    try:
        split = urlsplit(url)
        host = split.hostname
    except ValueError as exc:
        raise ValueError(f"the server address is not a URL: {exc}") from exc
    if split.scheme not in ("https", "http"):
        raise ValueError("the server address must be an https URL (http only on a loopback host)")
    if not host:
        raise ValueError("the server address must name a host")
    if "@" in split.netloc:
        raise ValueError("the server address must not carry credentials")
    if split.fragment or url.endswith("#"):
        raise ValueError("the server address must not carry a fragment")
    if split.scheme == "http" and not is_loopback_host(host):
        raise ValueError("the server address must be an https URL (http only on a loopback host)")
    return url


# -- the suggestion and the descriptor -----------------------------------------------------------


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def suggest_name(url: str, taken: Container[str]) -> str:
    """A free name for the server at ``url``: its host as a slug, numbered past every name in ``taken``.

    The host lower-cased, every run of characters outside ``[a-z0-9]`` turned into ``_``, a leading
    non-letter prefixed with ``mcp_``, cut to :data:`SUGGESTED_ID_MAX`; then ``_2``, ``_3``, … (the
    base cut to keep the whole within the limit) until the id is not in ``taken``.
    """
    base = _NOT_SLUG.sub("_", _host(url))
    if not base[:1].isalpha():
        # The separator a leading run already became is kept as the prefix's own.
        base = f"mcp{base}" if base.startswith("_") else f"mcp_{base}"
    base = base[:SUGGESTED_ID_MAX]
    if base not in taken:
        return base
    number = 2
    while True:
        suffix = f"_{number}"
        candidate = f"{base[: SUGGESTED_ID_MAX - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        number += 1


def suggested_display_name(url: str, discovered: DiscoveredAuthorization) -> str:
    """The display name an item created from ``url`` takes when none is given: the resource's name, else the host."""
    return discovered.resource_name or _host(url)


def address_spec_document(
    address: str,
    discovered: DiscoveredAuthorization,
    *,
    name: str,
    display_name: str | None,
    description: str,
    icon_url: str | None,
    category: str | None,
    scopes: list[str],
) -> dict[str, Any]:
    """The spec document of the one-item plugin an install from ``address`` records, under ``name``.

    One ``mcp-server`` item ``name`` that ships the connector ``name``: the discovered sign-in way
    and one sub-service :data:`SUB_SERVICE_ID` on the server's address requesting ``scopes``. Raises
    ``ValueError`` for a category that is not seeded.
    """
    chosen_category = category or DEFAULT_CATEGORY
    if chosen_category not in SEED_CATEGORY_IDS:
        raise ValueError(f"category {chosen_category} is not one of {', '.join(SEED_CATEGORY_IDS)}")
    shown = display_name or suggested_display_name(address, discovered)
    return {
        "spec_version": 1,
        "namespace": ADDRESS_NAMESPACE,
        "name": name.replace("_", "-"),
        "display_name": shown,
        "version": ADDRESS_VERSION,
        "description": description or shown,
        "icon": icon_url,
        "license": ADDRESS_LICENSE,
        "categories": [chosen_category],
        "provides": [
            {
                "kind": PluginItemKind.MCP_SERVER,
                "name": name,
                "description": description or shown,
                "connector": {
                    "id": name,
                    "category": chosen_category,
                    "ways": [SIGN_IN_WAY],
                    "sub_services": {
                        SUB_SERVICE_ID: {
                            "id": SUB_SERVICE_ID,
                            "display_name": shown,
                            "scopes": list(scopes),
                            "mcp_server": {"type": "http", "url": address},
                        }
                    },
                },
            }
        ],
    }


async def taken_names(manifest_dict: Mapping[str, Any]) -> set[str]:
    """Every name that is not free: a connector an installed item ships, a connection record, a client row."""
    taken = installed_connector_ids(manifest_dict)
    taken.update(row.slot.connector_id for row in await RedisPgConnectorTokenStore().list_all_including_expired())
    taken.update(row.connector_id for row in await client_store.active_client_store().enumerate_rows())
    return taken


async def name_taken_reason(name: str, manifest_dict: Mapping[str, Any]) -> str | None:
    """Why ``name`` is not free for an item created from an address, or ``None`` when it is."""
    if name in installed_connector_ids(manifest_dict):
        return "an installed item ships a connector of this name"
    rows = [
        row for row in await RedisPgConnectorTokenStore().list_all_including_expired() if row.slot.connector_id == name
    ]
    if rows:
        return f"{len(rows)} connection record(s) are still stored under this name"
    if await client_store.active_client_store().has_rows(name):
        return "client credentials are still stored under this name"
    return None
