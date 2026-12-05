"""The installed marketplace items as a caller reads them over HTTP (``GET /api/marketplace/installed``)."""

from __future__ import annotations

from typing import Any

from tai42_e2e.httpapi import ApiClient


async def installed_payload(api: ApiClient) -> dict[str, Any]:
    """The full installed-inventory body, ``{"installed": [...]}``, as ``api`` reads it."""
    payload = await api.get("/api/marketplace/installed")
    if not isinstance(payload, dict):
        raise AssertionError(f"/api/marketplace/installed did not return an object: {payload!r}")
    if not isinstance(payload.get("installed"), list):
        raise AssertionError(f"/api/marketplace/installed carries no 'installed' list: {payload!r}")
    return payload


async def installed_refs(api: ApiClient) -> dict[str, dict[str, Any]]:
    """The installed inventory's rows keyed by ref, as ``api`` reads it."""
    return {row["ref"]: row for row in (await installed_payload(api))["installed"]}
