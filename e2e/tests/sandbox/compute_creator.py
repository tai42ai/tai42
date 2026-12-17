"""A worker that creates one fake compute through the provider's primitives, then waits to be killed.

Run as ``python compute_creator.py <root> <stop>``; it reads the session's row and its spec as two JSON
lines on its stdin. With ``<stop>`` :data:`CREATED` it leaves a daemon in the compute it made through
an exec and prints one JSON line, the compute's ref and the daemon's pid; with :data:`BEFORE_KEEP` it
prints :data:`KEEPING` where it would keep the compute's holder, and never keeps it.
"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from typing import Final

from tai42_contract.sandbox import SandboxSessionSpec
from tai42_kit.sandbox import StartedHolder
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.open_reach_testing import open_reach_in_force

from tai42_e2e_fixtures.sandbox_registration import sandbox_registration_taken

CREATED: Final = "created"
BEFORE_KEEP: Final = "before-keep"
KEEPING: Final = "keeping"

# Prints the pid of a process it leaves running in a session, and so a process group, of its own.
LEAVE_A_DAEMON: Final = ["sh", "-c", "setsid sleep 600 </dev/null >/dev/null 2>&1 & echo $!"]


def _wait_to_be_killed() -> None:
    while True:
        signal.pause()


def _stopped_before_keep(_started: StartedHolder) -> None:
    print(KEEPING, flush=True)
    _wait_to_be_killed()


async def _create(root: str, stop: str) -> None:
    row = SessionRow(**json.loads(sys.stdin.readline()))
    spec = SandboxSessionSpec.model_validate_json(sys.stdin.readline())
    with sandbox_registration_taken():
        from tai42_e2e_fixtures.sandbox_provider import FakeSandbox
    if stop == BEFORE_KEEP:
        StartedHolder.keep = _stopped_before_keep  # type: ignore[method-assign]
    sandbox = FakeSandbox(root=root)
    with open_reach_in_force():
        ref = await sandbox._create_compute(row, spec, (), None, no_claim_to_lose)
    runtime = await sandbox._session(ref, row)
    left = await runtime._exec(LEAVE_A_DAEMON, cwd=runtime.workspace_path, timeout_seconds=30, max_output_bytes=65536)
    print(json.dumps({"ref": ref, "daemon": int(left.stdout)}), flush=True)


if __name__ == "__main__":
    asyncio.run(_create(sys.argv[1], sys.argv[2]))
    _wait_to_be_killed()
