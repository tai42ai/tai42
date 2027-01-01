"""A published app's lanes: the state each is read in, and the sleep and the end of the sandboxes of both."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ExecResult,
    SandboxError,
    SandboxPolicy,
    SandboxSession,
    SandboxSessionBeingCreatedError,
    SandboxSessionSpec,
    SandboxUnavailableError,
)
from tai42_kit.sandbox import ProviderRef
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.app.instance import build_app
from tai42_skeleton.db import owned_rows
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.publications.app_lanes import (
    START_OUTPUT_MAX_BYTES,
    LaneState,
    destroy_app,
    lane_state,
    lane_state_word,
    sleep_app,
    workspace_key,
)
from tai42_skeleton.publications.app_rows import AppRow, Lane, app_rows

from .._fakes.publication_app_rows import MemoryAppRows, install_app_rows
from ..sandbox.in_memory_provider import InMemorySandbox, InMemorySession

PUBLICATION = 7
STARTED_AT = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


class ShellSession(InMemorySession):
    """The in-memory session whose ``sh`` runs on this host, in a directory holding the workspace's files."""

    def _run(self, cmd: list[str], stdin: bytes) -> ExecResult:
        if cmd[0] != "sh":
            return super()._run(cmd, stdin)
        with tempfile.TemporaryDirectory() as workspace:
            for path, content in self.files.items():
                placed = Path(workspace, path.removeprefix(f"{self.workspace_path}/"))
                placed.parent.mkdir(parents=True, exist_ok=True)
                placed.write_bytes(content)
            ran = subprocess.run(cmd, cwd=workspace, capture_output=True, timeout=10, check=False)
        return ExecResult(
            exit_code=ran.returncode, stdout=ran.stdout.decode(errors="replace"), stderr=ran.stderr.decode()
        )


class AppSandbox(InMemorySandbox):
    """The in-memory provider over :class:`ShellSession`; ``finish_create``, where set, is what a create waits for."""

    session_cls = ShellSession
    finish_create: asyncio.Event | None = None

    def __init__(self) -> None:
        super().__init__()
        self.creating = asyncio.Event()

    async def _create_compute(self, *args: Any, **kwargs: Any) -> ProviderRef:
        self.creating.set()
        if self.finish_create is not None:
            await park_until(self.finish_create)
        return await super()._create_compute(*args, **kwargs)


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch, ledger_redis: object, open_reach: None) -> Iterator[AppSandbox]:
    """A bound app whose sandbox provider is the in-memory one."""
    provider = AppSandbox()
    provider.bind_policy(SandboxPolicy(egress="egress", isolation="container", scrub_transcript=False, durable=True))
    app = build_app()
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", provider)
        yield provider


@pytest.fixture
def no_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A bound app with no sandbox provider."""
    app = build_app()
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", None)
        yield


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> MemoryAppRows:
    return install_app_rows(monkeypatch, MemoryAppRows())


async def _brought_up(sandbox: AppSandbox, key: str) -> SandboxSession:
    return await sandbox.create_session(
        SandboxSessionSpec(
            image="app@sha256:" + "a" * 64,
            workspace_key=key,
            durability="persistent",
            home_path="/home/sandbox",
            ttl_seconds=1800,
        )
    )


async def _app_up(sandbox: AppSandbox, rows: MemoryAppRows, lane: Lane = "live", **row: Any) -> SandboxSession:
    """The sandbox of the publication's lane, running, and its row saying so."""
    session = await _brought_up(sandbox, workspace_key(PUBLICATION, lane))
    rows.rows[PUBLICATION, lane] = AppRow(session=session.id, **row)
    return session


async def _states(sandbox: AppSandbox) -> dict[str, str]:
    return {info.workspace_key: info.state for info in await sandbox.list_sessions()}


def test_each_lane_s_key_is_the_document_s_id_and_the_lane() -> None:
    assert workspace_key(7, "live") == "publication-7"
    assert workspace_key(7, "test") == "publication-7-test"


@pytest.mark.parametrize(
    ("row", "word"),
    [
        (AppRow(), "asleep"),
        (AppRow(starting=True, start_outcome="start_failed"), "starting"),
        (AppRow(start_outcome="start_failed", start_error="ended without listening"), "failed"),
        (AppRow(start_outcome="sandbox_failed", start_error="the image is gone"), "failed"),
        (AppRow(start_outcome="ok"), "asleep"),
    ],
)
@pytest.mark.usefixtures("sandbox")
async def test_the_state_of_a_lane_with_no_sandbox_up(rows: MemoryAppRows, row: AppRow, word: str) -> None:
    rows.rows[PUBLICATION, "live"] = row
    assert await lane_state_word(PUBLICATION, "live", version=1) == word
    assert await lane_state_word(PUBLICATION, "live", version=None) == "nothing published"


@pytest.mark.parametrize(
    ("row", "word"),
    [
        ({"start_outcome": "ok"}, "up"),
        ({"start_outcome": "ok", "starting": True}, "starting"),
        ({"start_outcome": "start_failed"}, "failed"),
        ({"start_outcome": "sandbox_failed"}, "failed"),
        ({}, "asleep"),
    ],
)
async def test_the_state_of_a_lane_whose_sandbox_runs(
    sandbox: AppSandbox, rows: MemoryAppRows, row: dict[str, Any], word: str
) -> None:
    session = await _app_up(sandbox, rows, **row)
    assert await lane_state_word(PUBLICATION, "live", version=1) == word
    await sandbox.sleep_session(session.id)
    assert await lane_state_word(PUBLICATION, "live", version=1) == ("asleep" if word == "up" else word)


@pytest.mark.usefixtures("sandbox")
async def test_a_lane_no_request_reached_is_asleep_and_holds_nothing(rows: MemoryAppRows) -> None:
    assert await lane_state(PUBLICATION, "test", version=4) == LaneState(
        state="asleep",
        version=4,
        held_version=None,
        held_profile=None,
        started_at=None,
        start_error=None,
        start_output=None,
    )


async def test_the_start_output_is_the_log_while_the_sandbox_runs_and_the_row_s_after(
    sandbox: AppSandbox, rows: MemoryAppRows
) -> None:
    held = {"held_version": 2, "held_profile": "small", "started_at": STARTED_AT, "start_outcome": "ok"}
    session = await _app_up(sandbox, rows, start_output="as the start ended", **held)
    await session.put_file(".tai42/start.log", b"dropped" + b"x" * (START_OUTPUT_MAX_BYTES - 4) + b"\0end")

    up = await lane_state(PUBLICATION, "live", version=3)
    await sandbox.sleep_session(session.id)
    asleep = await lane_state(PUBLICATION, "live", version=3)

    assert up == LaneState(
        state="up",
        version=3,
        held_version=2,
        held_profile="small",
        started_at=STARTED_AT,
        start_error=None,
        start_output="x" * (START_OUTPUT_MAX_BYTES - 4) + "\ufffdend",
    )
    assert (asleep.state, asleep.start_output) == ("asleep", "as the start ended")


async def test_a_running_sandbox_with_no_log_yet_gives_an_empty_output(
    sandbox: AppSandbox, rows: MemoryAppRows
) -> None:
    await _app_up(sandbox, rows, starting=True)
    assert (await lane_state(PUBLICATION, "live", version=1)).start_output == ""


async def test_a_log_that_cannot_be_read_is_an_error(sandbox: AppSandbox, rows: MemoryAppRows) -> None:
    session = await _app_up(sandbox, rows, start_outcome="ok")
    # A directory stands where the log should be.
    await session.put_file(".tai42/start.log/kept", b"")
    with pytest.raises(SandboxError, match="the start output could not be read"):
        await lane_state(PUBLICATION, "live", version=1)


async def test_a_sandbox_slept_since_its_state_was_read_gives_the_row_s_output(
    sandbox: AppSandbox, rows: MemoryAppRows, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await _app_up(sandbox, rows, start_outcome="ok", start_output="as the start ended")
    get_session = sandbox.get_session
    reads: list[str] = []

    async def slept_at_the_second_read(session_id: str) -> SandboxSession:
        reads.append(session_id)
        if len(reads) == 2:
            await sandbox.sleep_session(session_id)
        return await get_session(session_id)

    monkeypatch.setattr(sandbox, "get_session", slept_at_the_second_read)
    assert (await lane_state(PUBLICATION, "live", version=1)).start_output == "as the start ended"
    assert reads == [session.id, session.id]


async def test_the_sleep_sleeps_both_sandboxes_and_no_other_s(sandbox: AppSandbox, rows: MemoryAppRows) -> None:
    await _app_up(sandbox, rows)
    await _app_up(sandbox, rows, "test")
    await _brought_up(sandbox, workspace_key(PUBLICATION + 1, "live"))

    await sleep_app(PUBLICATION)

    assert await _states(sandbox) == {
        "publication-7": "asleep",
        "publication-7-test": "asleep",
        "publication-8": "running",
    }
    assert sandbox.removed == []


async def test_a_sandbox_being_brought_up_is_not_slept_and_the_other_one_is(
    sandbox: AppSandbox, rows: MemoryAppRows
) -> None:
    await _app_up(sandbox, rows, "test")
    sandbox.creating.clear()
    sandbox.finish_create = asyncio.Event()
    rows.rows[PUBLICATION, "live"] = AppRow(starting=True)
    wake = asyncio.create_task(_brought_up(sandbox, workspace_key(PUBLICATION, "live")))
    await wait_reached(sandbox.creating, "the create")

    await sleep_app(PUBLICATION)
    assert await _states(sandbox) == {"publication-7": "creating", "publication-7-test": "asleep"}
    with pytest.raises(SandboxSessionBeingCreatedError):
        await destroy_app(PUBLICATION)

    sandbox.finish_create.set()
    await wake


async def test_the_end_removes_both_sandboxes_with_their_disks_and_no_other_s(
    sandbox: AppSandbox, rows: MemoryAppRows
) -> None:
    session = await _app_up(sandbox, rows)
    await _app_up(sandbox, rows, "test")
    await sandbox.sleep_session(session.id)
    await _brought_up(sandbox, workspace_key(PUBLICATION + 1, "live"))

    await destroy_app(PUBLICATION)

    assert await _states(sandbox) == {"publication-8": "running"}
    assert set(sandbox.disks) == set(sandbox.homes) == {"publication-8"}


@pytest.mark.usefixtures("no_provider")
async def test_an_app_that_never_had_a_sandbox_needs_no_provider_and_one_that_had_does(rows: MemoryAppRows) -> None:
    await sleep_app(PUBLICATION)
    await destroy_app(PUBLICATION)

    rows.rows[PUBLICATION, "live"] = AppRow(starting=True)
    await destroy_app(PUBLICATION)

    rows.rows[PUBLICATION, "live"] = AppRow(session="session-a")
    with pytest.raises(SandboxUnavailableError):
        await sleep_app(PUBLICATION)
    with pytest.raises(SandboxUnavailableError):
        await destroy_app(PUBLICATION)


def test_a_deployment_with_no_skeleton_database_keeps_no_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owned_rows, "component_store_configured", lambda _component: False)
    with pytest.raises(NotSupportedError, match="the store of published apps is not configured"):
        app_rows()
