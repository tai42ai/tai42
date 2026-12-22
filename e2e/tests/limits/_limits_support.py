"""What the per-person settings sets act through: a principal of a neutral member, and a key of it."""

from __future__ import annotations

from collections.abc import Callable

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

# The catch-all scope the auth seed registers and maps every non-public route to.
_SCOPE = "e2e-all"


async def key_of(stack: TaiStack, root: ApiClient, uniq: Callable[[str], str], owner: str) -> ApiClient:
    """A client acting through a fresh key of ``owner``."""
    created = await root.post(
        "/api/auth/api-keys",
        json={
            "user_id": uniq("tpl-key"),
            "description": "e2e template key",
            "scopes": [_SCOPE],
            "owner_user_id": owner,
        },
    )
    return ApiClient(stack.origin(stack.port_a), auth_token=created["api_key"])


__all__ = ["key_of"]
