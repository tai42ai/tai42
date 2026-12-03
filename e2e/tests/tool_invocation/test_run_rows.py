"""The row a run's dispatch writes carries the identity it was bound as, its attempts and its usage.

Over ``runs_scope_stack`` (access control on), a restricted key's synchronous ``POST /api/run-tool``,
its MCP ``tools/call`` and its background submit each leave a row whose ``principal`` is the key's
person and whose ``key`` is the key; the same three from the person's account leave rows whose
``key`` is null. Each row records its one successful attempt and the usage the probe reported.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from tai42_e2e.runs_index import row_of
from tai42_e2e.stack import TaiStack

from ._runs_scope_support import USAGE, USAGE_PROBE, assert_recorded, provision_person, run_tool, submit_tool

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:tool_runs",
    "setting:tai42_e2e_fixtures.seams",
    "setting:seeded-access-control",
)


async def _over_mcp(stack: TaiStack, token: str) -> str:
    async with stack.mcp(port=stack.port_a, auth=token) as mcp:
        result = await mcp.call_tool(USAGE_PROBE, USAGE)
    assert not result.is_error, result
    data = result.data if result.data is not None else result.structured_content
    assert isinstance(data, dict), data
    return data["run"]


@pytest.mark.parametrize("door", ["api:tools", "mcp", "api:tools submit"])
async def test_a_restricted_keys_run_is_bound_as_the_key(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str], door: str
) -> None:
    person = await provision_person(runs_scope_stack, uniq, keys=1)
    (key,) = person.keys
    dispatch: dict[str, Callable[[], Awaitable[str]]] = {
        "api:tools": lambda: run_tool(key.api),
        "mcp": lambda: _over_mcp(runs_scope_stack, key.token),
        "api:tools submit": lambda: submit_tool(key.api),
    }
    run = await dispatch[door]()
    assert_recorded(await row_of(key.api, run), door=door.split()[0], principal=person.principal, key=key.key_id)


@pytest.mark.parametrize("door", ["api:tools", "mcp", "api:tools submit"])
async def test_an_account_bound_run_carries_no_key(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str], door: str
) -> None:
    person = await provision_person(runs_scope_stack, uniq)
    dispatch: dict[str, Callable[[], Awaitable[str]]] = {
        "api:tools": lambda: run_tool(person.account),
        "mcp": lambda: _over_mcp(runs_scope_stack, person.session),
        "api:tools submit": lambda: submit_tool(person.account),
    }
    run = await dispatch[door]()
    assert_recorded(await row_of(person.account, run), door=door.split()[0], principal=person.principal, key=None)


async def test_a_reported_cost_is_recorded_beside_the_tokens(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await provision_person(runs_scope_stack, uniq)
    run = await run_tool(person.account, arguments={**USAGE, "cost_usd": 0.25})
    row = await row_of(person.account, run)
    assert (row["inputTokens"], row["outputTokens"], row["costUsd"]) == (7, 3, 0.25), row
