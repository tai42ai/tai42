"""A reload of the reach on this host: through each running namespace's holder, or the session ended.

A reload writes the rules of every running session's namespace through its holder's door. A namespace whose
door the reload cannot write is ended by the manager by its session's durability: a persistent session is
put to sleep, its row ``asleep``, and the namespaces the reload could write keep running on the new reach.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tai42_kit.sandbox import apply_reach
from tai42_kit.sandbox.conformance_harness import overridden_settings

from ._support import Coordinates, LocalSandbox, compute_directory, reaches, session_spec

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]


async def test_a_namespace_that_fails_the_reload_is_ended_and_the_others_take_it(
    sandbox: LocalSandbox, coordinates: Coordinates
) -> None:
    allowed, denied = coordinates.public["allow_host"], coordinates.public["deny_host"]
    broken = await sandbox.create_session(session_spec("reload-broken", network="egress", durability="persistent"))
    kept = await sandbox.create_session(session_spec("reload-kept", network="egress"))
    assert await reaches(kept, denied)
    broken_compute = compute_directory(await sandbox.read_session(broken.id))
    # The harness breaks the namespace's door: no fifo stands where the reload writes the rules.
    (broken_compute / "rules").unlink()
    with overridden_settings(sandbox, egress_allow=[allowed.host]):
        ended = await apply_reach(sandbox, dict, tick=False)
        assert ended == [f"ended the session {broken.id}: its compute did not take the reach in force"]
        row = await sandbox.read_session(broken.id)
        assert row.state == "asleep"
        assert not broken_compute.exists()
        assert Path(compute_directory(await sandbox.read_session(kept.id))).exists()
        assert await reaches(kept, allowed)
        assert not await reaches(kept, denied)
