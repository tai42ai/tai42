"""The row a run's dispatch writes carries the identity it was bound as, its attempts and its usage.

Over ``runs_scope_stack`` (access control on), a member's key's MCP ``tools/call`` and background submit each
leave a row whose ``principal`` is the key's person and whose ``key`` is the key; the synchronous
``POST /api/run-tool`` is administrators' alone, refused to the member's key and to the member's account alike. An
administrator's un-narrowed key at ``POST /api/run-tool`` leaves a row whose ``key`` is that key, and the
administrator's account leaves rows whose ``key`` is null at all three doors. Each row records its one successful
attempt and the usage the probe reported.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from tai42_e2e.runs_index import row_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_refused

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


@pytest.mark.parametrize("door", ["mcp", "api:tools submit"])
async def test_a_restricted_keys_run_is_bound_as_the_key(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str], door: str
) -> None:
    person = await provision_person(runs_scope_stack, uniq, keys=1)
    (key,) = person.keys
    dispatch: dict[str, Callable[[], Awaitable[str]]] = {
        "mcp": lambda: _over_mcp(runs_scope_stack, key.token),
        "api:tools submit": lambda: submit_tool(key.api),
    }
    run = await dispatch[door]()
    assert_recorded(await row_of(key.api, run), door=door.split()[0], principal=person.principal, key=key.key_id)


async def test_the_one_shot_run_refuses_a_member_s_key_and_its_account_alike(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await provision_person(runs_scope_stack, uniq, keys=1)
    (key,) = person.keys
    for caller in (key.api, person.account):
        assert await run_refused(caller, USAGE_PROBE, **USAGE) == (403, "Forbidden")


async def test_an_administrator_s_un_narrowed_key_s_one_shot_run_is_bound_as_the_key(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    administrator = await provision_person(runs_scope_stack, uniq, keys=1, role="admin", key_scopes=["*"])
    (key,) = administrator.keys
    run = await run_tool(key.api)
    assert_recorded(await row_of(key.api, run), door="api:tools", principal=administrator.principal, key=key.key_id)


@pytest.mark.parametrize("door", ["api:tools", "mcp", "api:tools submit"])
async def test_an_administrator_s_account_bound_run_carries_no_key(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str], door: str
) -> None:
    administrator = await provision_person(runs_scope_stack, uniq, role="admin")
    dispatch: dict[str, Callable[[], Awaitable[str]]] = {
        "api:tools": lambda: run_tool(administrator.account),
        "mcp": lambda: _over_mcp(runs_scope_stack, administrator.session),
        "api:tools submit": lambda: submit_tool(administrator.account),
    }
    run = await dispatch[door]()
    row = await row_of(administrator.account, run)
    assert_recorded(row, door=door.split()[0], principal=administrator.principal, key=None)


async def test_a_reported_cost_is_recorded_beside_the_tokens(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    person = await provision_person(runs_scope_stack, uniq)
    run = await submit_tool(person.account, arguments={**USAGE, "cost_usd": 0.25})
    row = await row_of(person.account, run)
    assert (row["inputTokens"], row["outputTokens"], row["costUsd"]) == (7, 3, 0.25), row
