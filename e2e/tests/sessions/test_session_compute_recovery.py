"""A session's compute lost behind the platform's back: the ledger's recovery puts it to sleep and says why.

The sandbox probe ends the session's compute where the provider lists it, as a host losing it does, and runs the
provider's recovery, which finds the running row with no compute. The session reads ``asleep`` with
``compute_cause`` ``recovered`` and the recovery's finding on its detail and on the listing, and its next input
wakes it and runs its turn on its kept disks.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.sandbox_probe_ops import sandbox_probe
from tai42_e2e.session_files import file_put, session_file
from tai42_e2e.session_log import event_names, input_reply
from tai42_e2e.session_rows import listed_row
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "probe-tools")


async def test_a_compute_the_recovery_put_to_sleep_reads_recovered_with_its_finding_and_wakes_on_the_next_input(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await file_put(api, session_id, "kept.txt", b"kept")
    lost = (await api.get(f"/api/sessions/{session_id}"))["sandbox_session_id"]

    await sandbox_probe(sessions_stack, "end_compute", session_id=lost)
    acts = (await sandbox_probe(sessions_stack, "recover"))["acts"]
    assert any(lost in act for act in acts), acts

    finding = f"the provider lists no compute for the running row {lost} on workspace "
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["state"], detail["compute"], detail["compute_cause"]) == ("idle", "asleep", "recovered"), detail
    assert detail["compute_detail"].startswith(finding), detail
    listed = await listed_row(api, session_id)
    assert (listed["compute"], listed["compute_cause"], listed["compute_detail"]) == (
        "asleep",
        "recovered",
        detail["compute_detail"],
    )

    assert await input_reply(api, session_id, "after") == "echo: after"
    assert (await event_names(api, session_id)).count("session.woke") == 1
    assert await session_file(api, session_id, "kept.txt") == b"kept"
    await close(api, session_id)
