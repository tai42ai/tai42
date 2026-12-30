"""The time a file put into a session container is listed with, on the REAL Docker provider over a live engine.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.sandbox import SandboxSessionSpec

from ._support import TEST_HOME, TEST_IMAGE, open_sandbox


@pytest.mark.needs("no-stack", "helper:docker-engine")
async def test_a_file_put_and_the_directory_made_for_it_are_listed_with_the_time_of_the_put() -> None:
    spec = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="file-times",
        durability="ephemeral",
        network="egress",
        home_path=TEST_HOME,
        ttl_seconds=300,
    )
    async with open_sandbox() as sandbox:
        session = await sandbox.create_session(spec)
        try:
            # An archive entry's time is in whole seconds.
            before = datetime.now(UTC) - timedelta(seconds=1)
            await session.put_file("made/notes.txt", b"hello")
            after = datetime.now(UTC)
            [made] = [entry for entry in await session.list_dir(".") if entry.name == "made"]
            [notes] = await session.list_dir("made")
            assert notes.name == "notes.txt"
            assert before <= notes.modified_at <= after
            assert before <= made.modified_at <= after
        finally:
            await session.destroy()
