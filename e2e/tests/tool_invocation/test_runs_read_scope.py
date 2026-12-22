"""The runs index is read under the caller's scope: their own rows, and the rows of the presets they read.

Over ``runs_scope_stack`` (access control on): a restricted key lists the rows whose ``key`` it is
and nothing else — never a sibling key's, its person's account-bound ones or a shared preset's; a
person's account lists its own rows whole and the rows of a preset shared with it as their facts
only, and the owner of a shared preset lists a sharee's runs of it the same way; another person's
private row is never listed. A filter matches only what the caller reads of a row, the cursor pages
walk the scope and end where it ends, and the export carries the list's scope and reduction, refused
past its bound.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e.runs_index import listed, row_of
from tai42_e2e.stack import TaiStack

from ._runs_scope_support import USAGE, Person, create_shared_preset, provision_person, run_ids, submit_tool

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:tool_runs",
    "setting:tai42_e2e_fixtures.seams",
    "setting:seeded-access-control",
)

#: The fields every reader of a row reads; the rest of a row is its principal's alone.
_FACTS = {"kind", "door", "preset", "outcome", "costUsd", "inputTokens", "outputTokens", "startedAt", "endedAt"}


async def _shared_preset_runs(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[Person, Person, str]:
    """``owner`` saves a preset shared with ``sharee``; each runs it once. Answers ``(owner, sharee, preset)``."""
    owner = await provision_person(stack, uniq)
    sharee = await provision_person(stack, uniq, keys=1)
    preset = uniq("shared-probe").replace("_", "-")
    await create_shared_preset(owner.account, preset, [sharee.principal])
    await row_of(owner.account, await submit_tool(owner.account, preset, {}))
    await row_of(sharee.account, await submit_tool(sharee.account, preset, {}))
    return owner, sharee, preset


def _facts_only(rows: list[dict[str, Any]], preset: str) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("preset") == preset and "runId" not in row]


async def test_a_restricted_key_lists_its_own_rows_alone(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee, preset = await _shared_preset_runs(runs_scope_stack, uniq)
    (key,) = sharee.keys
    own = await submit_tool(key.api)
    await row_of(key.api, own)
    sibling_key = (await provision_person(runs_scope_stack, uniq, keys=1)).keys[0]
    await row_of(sibling_key.api, await submit_tool(sibling_key.api))
    account_bound = await submit_tool(sharee.account)
    await row_of(sharee.account, account_bound)

    rows = await listed(key.api)
    assert run_ids(rows) == {own}, rows
    assert all(row.get("key") == key.key_id for row in rows), rows
    assert _facts_only(rows, preset) == [], rows
    assert owner.principal not in {row.get("principal") for row in rows}, rows


async def test_a_person_reads_their_rows_whole_and_a_shared_presets_rows_as_their_facts(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee, preset = await _shared_preset_runs(runs_scope_stack, uniq)
    (key,) = sharee.keys
    through_key = await submit_tool(key.api)
    await row_of(key.api, through_key)
    own = await submit_tool(sharee.account)
    await row_of(sharee.account, own)
    stranger = await provision_person(runs_scope_stack, uniq)
    private = await submit_tool(stranger.account)
    await row_of(stranger.account, private)

    rows = await listed(sharee.account)
    assert {own, through_key} <= run_ids(rows), rows
    assert private not in run_ids(rows), rows
    assert all(row.get("principal") == sharee.principal for row in rows if "runId" in row), rows
    (owners_run,) = _facts_only(rows, preset)
    assert set(owners_run) == _FACTS, owners_run
    assert (owners_run["inputTokens"], owners_run["outputTokens"]) == (USAGE["input_tokens"], USAGE["output_tokens"])
    assert all(row.get("preset") is not None for row in rows if "runId" not in row), rows

    owners_rows = await listed(owner.account, preset=preset)
    assert len(_facts_only(owners_rows, preset)) == 1, owners_rows
    assert len(run_ids(owners_rows)) == 1, owners_rows


async def test_a_filter_matches_only_what_the_caller_reads_and_the_pages_end_where_the_scope_ends(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee, _preset = await _shared_preset_runs(runs_scope_stack, uniq)

    assert await listed(sharee.account, principal=owner.principal) == []
    named_self = await listed(sharee.account, principal=sharee.principal)
    assert named_self, named_self
    assert all(row.get("principal") == sharee.principal for row in named_self), named_self

    scope = await listed(sharee.account)
    assert len(scope) > 1, scope
    pages: list[list[dict[str, Any]]] = []
    query: dict[str, str | int] = {"page_size": 1}
    for _ in range(len(scope)):
        page = await sharee.account.get(f"/api/runs?{urlencode(query)}")
        pages.append(page["items"])
        if page["next_cursor"] is None:
            break
        query["cursor"] = page["next_cursor"]
    else:
        raise AssertionError(f"one-row pages of a {len(scope)}-row scope never ended: {pages}")
    assert len(pages) > 1, pages
    assert all(len(items) <= 1 for items in pages), pages
    walked = [row for items in pages for row in items]
    assert len({json.dumps(row, sort_keys=True) for row in walked}) == len(walked), walked
    assert walked == scope, (walked, scope)


async def test_the_export_carries_the_lists_scope_and_reduction(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _owner, sharee, preset = await _shared_preset_runs(runs_scope_stack, uniq)

    exported = await sharee.account.request_raw("GET", "/api/runs/export?format=json")
    assert exported.status_code == 200, exported.text
    items = exported.json()["items"]
    rows = await listed(sharee.account)
    assert run_ids(items) == run_ids(rows), (items, rows)
    assert _facts_only(items, preset) == _facts_only(rows, preset), (items, rows)


@pytest.mark.needs("setting:TAI_RUNS_EXPORT_MAX_ROWS=5")
async def test_an_export_past_its_bound_is_refused(runs_scope_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    person = await provision_person(runs_scope_stack, uniq)
    for _ in range(6):
        await row_of(person.account, await submit_tool(person.account))

    refused = await person.account.request_raw("GET", "/api/runs/export")
    assert refused.status_code == 413, refused.text
    assert refused.json()["error"] == "the export exceeds TAI_RUNS_EXPORT_MAX_ROWS (5); narrow the filters"
