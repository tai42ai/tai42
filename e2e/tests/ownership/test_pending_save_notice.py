"""The platform's notices of a failed and a discarded pending save, read through the feed per principal.

Over ``runs_scope_stack`` (access control on, the Postgres accounts provider, the runs index, a
recording monitoring backend): a signed-in editor's key runs ``e2e_write_then_defer`` detached, which
writes a record of the editor's own state and defers ``e2e_fail`` with no arguments in one states unit;
the call after the reply fails and the save is held as failed. Its notice is the platform's — no
``owner``, no ``key`` — ``about`` the runs-index row of the key's dispatch, so the row's principal and
key read it, through the account and the key, as every administrator does; another member never reads
it. The editor's discard of the save writes a second notice about the same run, read the same way.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.runs_index import listed
from tai42_e2e.stack import TaiStack
from tai42_e2e.state_records import declare_state
from tai42_e2e.tool_runs import await_succeeded, submit

from ._ownership_support import SignedInPerson, sign_in_person

pytestmark = pytest.mark.needs(
    "probe-tools",
    "kind:states",
    "kind:identity",
    "kind:interactions",
    "kind:accounts",
    "setting:seeded-access-control",
)

_FAILED = "A pending state save failed"
_DISCARDED = "Pending state save"


def _notices_about(listing: dict[str, Any], run_id: str, opening: str) -> list[dict[str, Any]]:
    return [
        note
        for note in listing["notifications"]
        if note["about"] == {"run": run_id} and note["message"].startswith(opening)
    ]


async def _dispatch_row(person: SignedInPerson) -> str:
    """The id of the runs-index row of ``person``'s key's one ``api:tools`` dispatch."""
    rows = await listed(person.key)
    (row,) = [row for row in rows if row["door"] == "api:tools"]
    assert (row["principal"], row["key"]) == (person.principal, person.key_id), row
    return row["runId"]


async def _read_by_its_run_and_administrators(
    stack: TaiStack, person: SignedInPerson, other: SignedInPerson, run_id: str, opening: str
) -> dict[str, Any]:
    """The one notice opening with ``opening`` about ``run_id``, as the run's key, account and the root read it."""

    async def noticed() -> list[dict[str, Any]] | None:
        return _notices_about(await person.key.get("/api/notifications"), run_id, opening) or None

    (notice,) = await wait_for_async(noticed, deadline=60.0, message=f"no {opening!r} notice names run {run_id!r}")
    assert (notice["owner"], notice["key"], notice["audience"]) == (None, None, None)
    for reader in (person.account, stack.api(port=stack.port_a)):
        assert _notices_about(await reader.get("/api/notifications"), run_id, opening) == [notice]
    for outsider in (other.account, other.key):
        assert _notices_about(await outsider.get("/api/notifications"), run_id, opening) == []
    return notice


async def _failed_save_of(api: ApiClient, run_id: str) -> dict[str, Any]:
    """The failed save of ``run_id``, listed to ``api``'s caller, who may use its state."""

    async def held() -> dict[str, Any] | None:
        page = await api.get("/api/state-pending-saves?status=failed")
        saves = [save for save in page["items"] if save["run_id"] == run_id]
        return saves[0] if saves else None

    return await wait_for_async(held, deadline=60.0, message=f"no failed pending save names run {run_id!r}")


async def test_a_failed_and_a_discarded_save_s_notices_are_about_its_run_and_read_by_the_run_s_principal_and_key(
    runs_scope_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = runs_scope_stack
    person = await sign_in_person(stack, uniq, role="editor")
    other = await sign_in_person(stack, uniq, role="editor")
    state = uniq("held_save")
    await declare_state(person.account, state, "thread", {"note": {"type": "string"}})
    arguments = {"state": state, "key": "t-held", "target": "e2e_fail"}
    submitted = await submit(person.key, "e2e_write_then_defer", arguments)
    await await_succeeded(person.key, submitted, deadline=60.0)
    run_id = await _dispatch_row(person)

    failed = await _read_by_its_run_and_administrators(stack, person, other, run_id, _FAILED)
    assert f"run {run_id}" in failed["message"]

    save = await _failed_save_of(person.account, run_id)
    await person.account.delete(f"/api/state-pending-saves/{save['id']}")
    discarded = await _read_by_its_run_and_administrators(stack, person, other, run_id, _DISCARDED)
    assert discarded["message"] == (
        f"Pending state save {save['id']} was discarded: "
        "what it had not applied is dropped, records already applied stay."
    )
