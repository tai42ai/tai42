"""A run's trace is read through the runs-index row naming it.

Over ``runs_scope_stack`` (access control on), the four trace routes pass the row's principal —
through its account — and the restricted key the row's ``key`` names to the monitoring reader,
and answer ``404 trace <id> is not yours or does not exist`` to a sibling key, to a sharee of the
row's preset and to a caller naming a trace no row names. The stack's recording backend names
every run's trace by one id and reads none back, so a refused caller here is one with no row of
its own, and a passed caller meets the reader's own answer instead of the refusal. A row read as
its facts only carries no ``traceId``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.runs_index import listed, row_of
from tai42_e2e.stack import TaiStack

from ._runs_scope_support import TRACE_REFUSAL, create_shared_preset, provision_person, submit_tool

pytestmark = pytest.mark.needs(
    "kind:identity", "kind:accounts", "setting:tai42_e2e_fixtures.seams", "setting:seeded-access-control"
)

_ROUTES = (
    "/api/observability/runs/{}/trace",
    "/api/observability/runs/{}/trace/outline",
    "/api/observability/runs/{}/spans/e2e-span/resolved?field=input",
    "/api/observability/runs/{}/trace/export",
)


async def _answers(api: ApiClient, trace_id: str) -> list[tuple[int, Any]]:
    answers = []
    for route in _ROUTES:
        response = await api.request_raw("GET", route.format(trace_id))
        answers.append((response.status_code, response.json().get("error")))
    return answers


def _refused(trace_id: str) -> list[tuple[int, Any]]:
    return [(404, TRACE_REFUSAL.format(trace_id))] * len(_ROUTES)


async def test_a_trace_passes_its_rows_principal_and_key_and_refuses_every_other_caller(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = await provision_person(runs_scope_stack, uniq, keys=2)
    key, sibling = owner.keys
    run = await submit_tool(key.api)
    trace_id = (await row_of(key.api, run))["traceId"]
    assert trace_id, run

    for reader in (key.api, owner.account):
        answers = await _answers(reader, trace_id)
        assert all(answer != _refused(trace_id)[0] for answer in answers), answers
    assert await _answers(sibling.api, trace_id) == _refused(trace_id)
    unknown = uniq("no-such-trace")
    assert await _answers(owner.account, unknown) == _refused(unknown)


async def test_a_sharee_is_refused_the_trace_and_reads_the_row_with_no_trace_id(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = await provision_person(runs_scope_stack, uniq)
    sharee = await provision_person(runs_scope_stack, uniq)
    preset = uniq("traced-probe").replace("_", "-")
    await create_shared_preset(owner.account, preset, [sharee.principal])
    trace_id = (await row_of(owner.account, await submit_tool(owner.account, preset, {})))["traceId"]

    (facts,) = await listed(sharee.account, preset=preset)
    assert "traceId" not in facts, facts
    assert await _answers(sharee.account, trace_id) == _refused(trace_id)
