"""The templates limit at its seam, ``POST /api/agents``: counted over every principal of the person."""

from __future__ import annotations

from collections.abc import Callable

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import LIMITS_NEUTRAL_MEMBERS
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND

# The catch-all scope the auth seed registers and maps every non-public route to.
_SCOPE = "e2e-all"


async def _ensure_human(root: ApiClient, user_id: str) -> None:
    standing = {row["user_id"] for row in await root.get("/api/auth/principals")}
    if user_id not in standing:
        await root.post(
            "/api/auth/principals",
            json={"kind": "human", "user_id": user_id, "display_name": user_id, "role": "editor"},
        )


async def _key_of(stack: TaiStack, root: ApiClient, uniq: Callable[[str], str], owner: str) -> ApiClient:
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


async def test_the_create_past_the_person_s_templates_limit_is_refused(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    first, second = LIMITS_NEUTRAL_MEMBERS["e2e-lim-two"]
    for principal in (first, second):
        await _ensure_human(root, principal)
    as_first = await _key_of(limits_stack, root, uniq, first)
    as_second = await _key_of(limits_stack, root, uniq, second)
    owned = 0
    for client, principal in ((as_first, first), (as_second, second)):
        owned += len([row for row in (await client.get("/api/agents"))["items"] if row["owner"] == principal])
    await root.put("/api/limits/e2e-lim-two", json={"max_agents": owned + 2})
    try:
        body = {"kind": FAKE_KIND, "instructions": "Answer in one line."}
        await as_first.post("/api/agents", json={**body, "name": uniq("tpl")})
        await as_second.post("/api/agents", json={**body, "name": uniq("tpl")})
        refused_name = uniq("tpl")
        refusal = await as_first.post("/api/agents", json={**body, "name": refused_name}, expect=429)
        assert refusal == {"error": f"you have {owned + 2} agents; the limit is {owned + 2}."}
        assert refused_name not in {row["name"] for row in (await as_first.get("/api/agents"))["items"]}
    finally:
        await root.put("/api/limits/e2e-lim-two", json={"max_agents": None})
