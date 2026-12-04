"""The templates limit at its seam, ``POST /api/agents``: counted over every principal of the person."""

from __future__ import annotations

from collections.abc import Callable

from tai42_e2e.index_pages import listed_rows
from tai42_e2e.manifests import LIMITS_NEUTRAL_MEMBERS
from tai42_e2e.principals import ensure_human
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND

from ._limits_support import key_of


async def test_the_create_past_the_person_s_templates_limit_is_refused(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    first, second = LIMITS_NEUTRAL_MEMBERS["e2e-lim-two"]
    for principal in (first, second):
        await ensure_human(root, principal)
    as_first = await key_of(limits_stack, root, uniq, first)
    as_second = await key_of(limits_stack, root, uniq, second)
    owned = 0
    for client, principal in ((as_first, first), (as_second, second)):
        owned += len([row for row in (await listed_rows(client, "/api/agents")).values() if row["owner"] == principal])
    await root.put("/api/limits/e2e-lim-two", json={"max_agents": owned + 2})
    try:
        body = {"kind": FAKE_KIND, "instructions": "Answer in one line."}
        await as_first.post("/api/agents", json={**body, "name": uniq("tpl")})
        await as_second.post("/api/agents", json={**body, "name": uniq("tpl")})
        refused_name = uniq("tpl")
        refusal = await as_first.post("/api/agents", json={**body, "name": refused_name}, expect=429)
        assert refusal == {"error": f"you have {owned + 2} agents; the limit is {owned + 2}."}
        assert refused_name not in await listed_rows(as_first, "/api/agents")
    finally:
        await root.put("/api/limits/e2e-lim-two", json={"max_agents": None})
