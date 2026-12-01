"""A session's compute lost behind the platform's back: the ledger's recovery puts it to sleep and says why.

The sandbox probe ends the session's compute where the provider lists it, as a host losing it does, and runs the
provider's recovery, which finds the running row with no object. The session reads ``asleep`` with
``compute_cause`` ``recovered`` and the recovery's finding on its detail and on the listing, and its next input
wakes it and runs its turn on its kept disks.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import close, event, events, final_text, opened, person, sandbox_probe, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "probe-tools")


async def test_a_compute_the_recovery_put_to_sleep_reads_recovered_with_its_finding_and_wakes_on_the_next_input(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    put = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/kept.txt", content=b"kept")
    assert put.status_code == 200, put.text
    lost = (await api.get(f"/api/sessions/{session_id}"))["sandbox_session_id"]

    await sandbox_probe(sessions_stack, "end_compute", session_id=lost)
    acts = (await sandbox_probe(sessions_stack, "recover"))["acts"]
    assert any(lost in act for act in acts), acts

    finding = f"the provider lists no object for the running row {lost} on workspace "
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["state"], detail["compute"], detail["compute_cause"]) == ("idle", "asleep", "recovered"), detail
    assert detail["compute_detail"].startswith(finding), detail
    (listed,) = [row for row in (await api.get("/api/sessions"))["items"] if row["id"] == session_id]
    assert (listed["compute"], listed["compute_cause"], listed["compute_detail"]) == (
        "asleep",
        "recovered",
        detail["compute_detail"],
    )

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "after"})
    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, 1) == "echo: after"
    assert [frame["event"] for frame in await events(api, session_id)].count("session.woke") == 1
    kept = await api.request_raw("GET", f"/api/sessions/{session_id}/files/kept.txt")
    assert kept.content == b"kept"
    await close(api, session_id)
