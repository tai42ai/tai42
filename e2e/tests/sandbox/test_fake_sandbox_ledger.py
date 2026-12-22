"""The process-based fake provider under the kit's ledger, read from the host: markers, leftovers, workers, recovery.

Each case drives the provider in-process over a real Redis ledger and reads what the host shows of it: the marker file
on each disk and what a create over a disk that lost its own makes, the compute a stopped creator left, a session used
from a worker that did not create it, each act of the recovery on the provider's directories, and where a session's env
is never found.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    SESSION_MARKER_NAME,
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    SandboxDiskLostError,
    SandboxError,
    SandboxRefusedError,
    SandboxStreamChunk,
)
from tai42_kit.sandbox import (
    ComputeMarkers,
    HostProcess,
    ListedEnvironment,
    SessionFacts,
    make_compute_directory,
    permissive_policy,
    write_session_facts,
)
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import overridden_settings, raising, runtime_of, wrapped_primitive
from tai42_kit.sandbox.environment import path_entries
from tai42_kit.sandbox.host_session_facts import FACTS_NAME

from tai42_e2e import wait_for_async

from .conftest import FAKE_HOME, FAKE_IMAGE, fake_spec, fixture_module

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]


def _disk(sandbox: Any, disk: str, key: str) -> Path:
    return Path(sandbox.workspace_disk(key) if disk == "workspace" else sandbox.home_disk(key))


def _peer(sandbox: Any) -> Any:
    peer = sandbox.peer()
    peer.bind_policy(permissive_policy())
    return peer


async def _leftover_compute(sandbox: Any, key: str, row_id: str, durability: Any = "persistent") -> Path:
    """A compute on ``key`` carrying ``row_id``, not yet held, that no create of the case made."""
    made = await make_compute_directory(
        Path(sandbox.root, ".compute"),
        ComputeMarkers.of_session(workspace_key=key, row_id=row_id, spec=fake_spec(key, durability)),
        end_holder=sandbox._end_held_compute,
    )
    return made.directory


# ---- the disk markers --------------------------------------------------------


async def test_the_first_create_marks_both_disks_with_the_key_and_a_wake_leaves_them(fake_sandbox: Any) -> None:
    key = "marked"
    session = await fake_sandbox.create_session(fake_spec(key, "persistent"))
    markers = [_disk(fake_sandbox, disk, key) / SESSION_MARKER_NAME for disk in SANDBOX_DISKS]
    assert [marker.read_text() for marker in markers] == [f"{key}\n"] * 2
    written = [marker.stat().st_mtime_ns for marker in markers]
    await fake_sandbox.sleep_session(session.id)
    woken = await fake_sandbox.create_session(fake_spec(key, "persistent"))
    assert [marker.stat().st_mtime_ns for marker in markers] == written
    await woken.destroy()


@pytest.mark.parametrize("door", ["wake", "adoption"])
@pytest.mark.parametrize("disk", SANDBOX_DISKS)
@pytest.mark.parametrize("lost", ["no marker", "another's marker", "no disk"])
async def test_a_create_over_a_disk_that_lost_its_marker_is_refused_and_the_key_stays_as_it_was(
    fake_sandbox: Any, door: str, disk: str, lost: str
) -> None:
    key = "lost"
    spec = fake_spec(key, "persistent")
    session = await fake_sandbox.create_session(spec)
    if door == "wake":
        await fake_sandbox.sleep_session(session.id)
    else:
        await session.destroy(remove_workspace=False)
    path = _disk(fake_sandbox, disk, key)
    if lost == "no marker":
        (path / SESSION_MARKER_NAME).unlink()
    elif lost == "another's marker":
        (path / SESSION_MARKER_NAME).write_text("another\n")
    else:
        shutil.rmtree(path)

    with pytest.raises(SandboxDiskLostError) as refused:
        await fake_sandbox.create_session(spec)

    marker_id = "another" if lost == "another's marker" else None
    found = "no marker" if marker_id is None else "marker of another"
    assert (refused.value.disk, refused.value.marker_id) == (disk, marker_id)
    assert str(refused.value) == f"{disk} lost: {found}"
    assert fake_sandbox.compute_dirs(key) == []
    assert path.exists() == (lost != "no disk")
    row = await fake_sandbox.session_ledger.read_workspace_row(key)
    if door == "wake":
        assert (row.id, row.state, row.state_cause) == (session.id, "asleep", "sleep")
        await fake_sandbox.destroy_session(session.id)
    else:
        # The disks are kept still: the next create meets them again.
        assert row is None
        with pytest.raises(SandboxDiskLostError):
            await fake_sandbox.create_session(spec)
        await fake_sandbox.remove_workspace(key)
    fresh = await fake_sandbox.create_session(spec)
    await fresh.destroy()


async def test_a_create_over_kept_disks_adopts_them_under_a_new_row(fake_sandbox: Any) -> None:
    spec = fake_spec("adopted", "persistent")
    first = await fake_sandbox.create_session(spec)
    await first.put_file("kept.txt", b"kept")
    await first.destroy(remove_workspace=False)
    adopted = await fake_sandbox.create_session(spec)
    try:
        assert adopted.id != first.id
        assert await adopted.get_file("kept.txt") == b"kept"
    finally:
        await adopted.destroy()


# ---- a create that fails ---------------------------------------------------------


async def test_a_first_create_that_could_not_make_its_home_leaves_neither_disk(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "half-made"
    made = fixture_module().make_dir

    def _home_refused(path: str) -> None:
        if path == fake_sandbox.home_disk(key):
            raise SandboxError("the host refused the home")
        made(path)

    monkeypatch.setattr(fixture_module(), "make_dir", _home_refused)
    with pytest.raises(SandboxError, match="the host refused the home"):
        await fake_sandbox.create_session(fake_spec(key, "persistent"))
    assert [_disk(fake_sandbox, disk, key).exists() for disk in SANDBOX_DISKS] == [False, False]
    assert await fake_sandbox.list_sessions() == []


async def test_a_first_create_its_image_refuses_leaves_neither_disk(fake_sandbox: Any) -> None:
    key = "refused-first"
    environment = PreparedEnvironment(image="fake-switch/create-refused:first", home_path=FAKE_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    with pytest.raises(SandboxRefusedError, match="refuses to create"):
        await fake_sandbox.create_session(fake_spec(key, "persistent", prepared=ref))
    assert [_disk(fake_sandbox, disk, key).exists() for disk in SANDBOX_DISKS] == [False, False]


async def test_a_create_that_failed_after_its_compute_directory_was_made_removes_it(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _failing(directory: Path, facts: Any) -> None:
        assert directory.is_dir()
        raise SandboxError("the host refused the session's facts")

    monkeypatch.setattr(fixture_module(), "write_session_facts", _failing)
    for durability in ("ephemeral", "persistent"):
        with pytest.raises(SandboxError, match="the host refused the session's facts"):
            await fake_sandbox.create_session(fake_spec("half-up", durability))
        assert fake_sandbox.compute_dirs("half-up") == []


async def test_a_create_removes_the_compute_a_stopped_creator_left_on_its_key(fake_sandbox: Any) -> None:
    leftover = await _leftover_compute(fake_sandbox, "leftover", "sbx-stopped")
    beside = await _leftover_compute(fake_sandbox, "beside", "sbx-beside")
    session = await fake_sandbox.create_session(fake_spec("leftover", "persistent"))
    try:
        assert (leftover.exists(), beside.exists()) == (False, True)
        row = await fake_sandbox.read_session(session.id)
        assert fake_sandbox.compute_dirs("leftover") == [row.provider_ref["dir"]]
    finally:
        await session.destroy()


# ---- a session on a worker that did not create it ---------------------------------


async def test_a_worker_that_did_not_create_a_session_runs_its_execs_files_and_touch(fake_sandbox: Any) -> None:
    created = await fake_sandbox.create_session(fake_spec("shared", "persistent", env={"GREETING": SecretStr("hello")}))
    handle = await _peer(fake_sandbox).get_session(created.id)
    await handle.put_file("from-the-peer.txt", b"peer")
    shown = await handle.exec(["sh", "-c", 'printf "%s %s" "$GREETING" "$HOME"'], timeout_seconds=30)
    assert shown.stdout == f"hello {os.path.realpath(fake_sandbox.home_disk('shared'))}", shown
    await handle.touch()
    assert await created.get_file("from-the-peer.txt") == b"peer"
    await handle.destroy()
    assert fake_sandbox.compute_dirs("shared") == []


async def test_a_worker_refuses_a_session_whose_facts_name_no_home(fake_sandbox: Any) -> None:
    created = await fake_sandbox.create_session(fake_spec("homeless", "persistent"))
    [compute] = fake_sandbox.compute_dirs("homeless")
    Path(compute, FACTS_NAME).unlink()
    write_session_facts(Path(compute), SessionFacts(workspace_path=fake_sandbox.workspace_disk("homeless")))
    try:
        handle = await _peer(fake_sandbox).get_session(created.id)
        with pytest.raises(SandboxError, match="name no home, or an image that is no string"):
            await handle.exec(["true"], timeout_seconds=30)
    finally:
        await fake_sandbox.destroy_session(created.id)


async def test_a_worker_refuses_a_session_whose_facts_name_an_image_that_is_no_string(fake_sandbox: Any) -> None:
    created = await fake_sandbox.create_session(fake_spec("imageless", "persistent"))
    [compute] = fake_sandbox.compute_dirs("imageless")
    Path(compute, FACTS_NAME).unlink()
    facts = SessionFacts(
        workspace_path=fake_sandbox.workspace_disk("imageless"),
        fields={"home_path": fake_sandbox.home_disk("imageless"), "image": 5},
    )
    write_session_facts(Path(compute), facts)
    try:
        handle = await _peer(fake_sandbox).get_session(created.id)
        with pytest.raises(SandboxError, match="name no home, or an image that is no string"):
            await handle.exec(["true"], timeout_seconds=30)
    finally:
        await fake_sandbox.destroy_session(created.id)


async def test_a_compute_another_worker_removed_has_no_process_left_and_takes_none_after_this_workers_next_listing(
    fake_sandbox: Any,
) -> None:
    session = await fake_sandbox.create_session(fake_spec("removed-elsewhere"))
    runtime: Any = await runtime_of(session)
    handle = await session.exec_start(["sleep", "60"], timeout_seconds=120)
    await _peer(fake_sandbox).destroy_session(session.id)
    assert [chunk async for chunk in handle.output if isinstance(chunk, SandboxStreamChunk)] == []
    assert runtime.command_lines() == []
    assert await fake_sandbox._list_objects() == []
    with pytest.raises(SandboxError, match="has ended"):
        await runtime._spawn(["sleep", "60"], cwd="/", stdin=False)


async def test_an_exec_the_compute_s_end_overtook_is_killed_and_refused(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await fake_sandbox.create_session(fake_spec("overtaken"))
    spawned: list[HostProcess] = []
    spawn = HostProcess.spawn

    async def _spawn_as_the_compute_ends(*args: Any, **kwargs: Any) -> HostProcess:
        spawned.append(await spawn(*args, **kwargs))
        await session.destroy()
        return spawned[0]

    monkeypatch.setattr(HostProcess, "spawn", _spawn_as_the_compute_ends)
    with pytest.raises(SandboxError, match="has ended"):
        await session.exec(["sleep", "60"], timeout_seconds=120)
    [process] = spawned
    assert not process.running


# ---- the recovery ----------------------------------------------------------------


async def test_the_recovery_ends_a_compute_no_row_names_and_keeps_its_disks(fake_sandbox: Any) -> None:
    key = "unheld"
    session = await fake_sandbox.create_session(fake_spec(key, "persistent"))
    await fake_sandbox.sleep_session(session.id)
    gone = await _leftover_compute(fake_sandbox, "gone", "sbx-gone", "ephemeral")
    asleep = await _leftover_compute(fake_sandbox, key, session.id)

    acts = await _peer(fake_sandbox).recover_orphans()

    assert len(acts) == 2, acts
    assert any(str(gone) in act and act.endswith("whose row sbx-gone is gone") for act in acts), acts
    assert any(str(asleep) in act and act.endswith(f"whose row {session.id} is asleep") for act in acts), acts
    assert (gone.exists(), asleep.exists()) == (False, False)
    assert all(_disk(fake_sandbox, disk, key).is_dir() for disk in SANDBOX_DISKS)
    await fake_sandbox.destroy_session(session.id)


async def test_the_recovery_ends_the_compute_of_a_create_whose_claim_lapsed_and_removes_its_row(
    fake_sandbox: Any,
) -> None:
    key = "stopped"
    failing = raising(SandboxError("the host did not answer"))
    with (
        wrapped_primitive(fake_sandbox, "_session", failing),
        wrapped_primitive(fake_sandbox, "_destroy_compute", failing),
        wrapped_primitive(fake_sandbox.session_ledger, "remove_claimed", failing),
        overridden_settings(fake_sandbox, create_timeout_seconds=0.5),
        pytest.raises(SandboxError, match="the host did not answer"),
    ):
        await fake_sandbox.create_session(fake_spec(key))
    [compute] = fake_sandbox.compute_dirs(key)
    row = await fake_sandbox.session_ledger.read_workspace_row(key)
    assert row.state == "creating"

    acts = await wait_for_async(
        _peer(fake_sandbox).recover_orphans, deadline=10.0, interval=0.1, message="the create's claim never lapsed"
    )

    assert len(acts) == 1, acts
    assert acts[0].startswith(f"removed the creating row {row.id} on workspace {key} whose claim lapsed"), acts
    assert compute in acts[0], acts
    assert not os.path.exists(compute)
    assert await fake_sandbox.list_sessions() == []


async def test_the_recovery_removes_an_environment_a_stopped_preparer_left(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="stopped-prepare", home_path=FAKE_HOME)
    ready = await fake_sandbox.prepare_environment(PreparedEnvironment(image=FAKE_IMAGE, home_path=FAKE_HOME))
    half_made = Path(fake_sandbox.prepared_dir(environment.cache_key))
    half_made.mkdir()
    claim = Claim.new(60)
    assert await fake_sandbox.environment_ledger.take_free(environment.cache_key, claim)
    assert await fake_sandbox.recover_orphans() == []
    assert half_made.is_dir()

    await fake_sandbox.environment_ledger.remove_claimed(environment.cache_key, claim)
    [act] = await fake_sandbox.recover_orphans()

    assert act.startswith(f"removed the prepared environment {environment.cache_key}"), act
    assert await fake_sandbox._list_objects() == [ListedEnvironment(cache_key=ready.cache_key)]


async def test_a_prepare_replaces_what_stands_under_its_key(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(
        base_image=FAKE_IMAGE, packages=PreparedEnvironmentPackages(pip=["kept-tool"]), home_path=FAKE_HOME
    )
    prepared = Path(fake_sandbox.prepared_dir(environment.cache_key))
    leftover = prepared / "leftover"
    leftover.mkdir(parents=True)
    await fake_sandbox.prepare_environment(environment)
    venv_bin, _ = path_entries(str(prepared))
    written = sorted(str(path.relative_to(prepared)) for path in prepared.rglob("*") if path.is_file())
    assert written == sorted(["definition.json", str(Path(venv_bin, "kept-tool").relative_to(prepared))]), written


# ---- where a session's env is never found -----------------------------------------


async def test_a_session_s_env_is_in_no_row_ref_record_or_listing_and_its_one_file_is_the_provider_s_alone(
    fake_sandbox: Any,
) -> None:
    value = "a-value-of-the-session-s-env"
    session = await fake_sandbox.create_session(fake_spec("secret", "persistent", env={"ACME": SecretStr(value)}))
    try:
        await session.exec_start(["sleep", "60"], timeout_seconds=120)
        row = await fake_sandbox.read_session(session.id)
        described = await fake_sandbox.describe(row)
        assert "sleep 60" in described
        assert all(value not in text for text in (described, repr(row), repr(await session.info())))
        [compute] = fake_sandbox.compute_dirs("secret")
        holding = [path for path in Path(fake_sandbox.root).rglob("*") if path.is_file() and value in path.read_text()]
        assert holding == [Path(compute, "private", "tai-env")]
        assert stat.S_IMODE(holding[0].stat().st_mode) == 0o600
    finally:
        await session.destroy()
    with pytest.raises(SandboxError, match="the host shows no compute"):
        await fake_sandbox.describe(row)
