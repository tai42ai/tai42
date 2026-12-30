"""The files the platform keeps in the session container's private directory, on the REAL Docker provider.

An exec whose command leaves a process holding its output ends once that process has ended,
and leaves no output identity of its own behind there: the next exec in the session lists
only its own. A session whose command empties ``/tmp`` runs the next ones with its environment, and stops one that runs.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import time

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SandboxSessionSpec, SandboxStreamExit

from ._support import TEST_HOME, TEST_IMAGE, open_sandbox


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_an_exec_whose_output_a_process_it_started_held_leaves_no_identity_behind() -> None:
    spec = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="exec-files-identity",
        durability="ephemeral",
        network="egress",
        home_path=TEST_HOME,
        ttl_seconds=300,
    )
    async with open_sandbox() as sandbox:
        session = await sandbox.create_session(spec)
        try:
            # The holder inherits the exec's stdout and outlives the command; the exec ends once
            # it has ended by itself.
            started = time.monotonic()
            held = await session.exec(["sh", "-c", "setsid sh -c 'sleep 1' &"], timeout_seconds=30)
            took = time.monotonic() - started
            assert held.exit_code == 0
            assert took >= 1
            listing = await session.exec(
                ["sh", "-c", "ls /run/tai42 | grep '^tai-exec\\..*\\.out$'"], timeout_seconds=30
            )
            assert listing.exit_code == 0
            assert len(listing.stdout.splitlines()) == 1, listing.stdout
        finally:
            await session.destroy()


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_a_session_whose_temp_folder_was_emptied_goes_on() -> None:
    spec = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="exec-files-emptied",
        durability="ephemeral",
        network="egress",
        home_path=TEST_HOME,
        ttl_seconds=300,
        env={"SESSION_VALUE": SecretStr("kept")},
    )
    async with open_sandbox() as sandbox:
        session = await sandbox.create_session(spec)
        try:
            running = await session.exec_start(["sleep", "300"], timeout_seconds=300)
            emptied = await session.exec(["sh", "-c", "touch /tmp/a && rm -rf /tmp/* /tmp/.[!.]*"], timeout_seconds=30)
            assert emptied.exit_code == 0, emptied.stderr
            read = await session.exec(["sh", "-c", 'echo "$SESSION_VALUE"; ls -A /tmp'], timeout_seconds=30)
            assert (read.exit_code, read.stdout) == (0, "kept\n"), read.stderr
            await running.kill()
            assert [item async for item in running.output] == [SandboxStreamExit(exit_code=137)]
        finally:
            await session.destroy()
