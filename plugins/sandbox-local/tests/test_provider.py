"""The local provider through the kit's verbs, on the stand-in tools of :mod:`fake_host`.

Each test drives a ``LocalSandbox`` over a temp root and asserts the clean env, the containment of
the files door, durability to the host's directories, the loud refusal of what the provider cannot
enforce, and the recovery.
"""

from __future__ import annotations

import errno
import os
import re
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    SandboxError,
    SandboxExecTimeoutError,
    SandboxPathOutsideWorkspaceError,
    SandboxSession,
    SandboxSpecRejectedError,
    SandboxStreamExit,
)
from tai42_kit.sandbox import (
    ComputeHolder,
    ComputeMarkers,
    ListedCompute,
    compute_directory_of,
    write_compute_record,
)
from tai42_kit.sandbox.conformance_harness import moved_clock, permissive_policy, runtime_of
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_sandbox_local.provider import LocalSandbox

from .conftest import local_sandbox, session_spec
from .fake_host import FakeHost


def _compute_dirs(root: Path, key: str) -> list[Path]:
    """The compute directories of ``key`` under the provider's control directory."""
    return sorted(path for path in (root / ".tai-sandbox").glob(f"{key}.*") if path.is_dir())


def _refuse_new_entries_in(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Make ``os.mkdir`` refuse a new entry in ``directory``, as the kernel does in a directory closed to writes."""
    make_directory = os.mkdir

    def refuse_in_the_directory(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent == directory and not os.path.lexists(path):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        make_directory(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", refuse_in_the_directory)


async def _dead_holder_compute(root: Path, key: str) -> Path:
    """A compute directory whose record names a holder that ran and ended: a crashed worker's leftover."""
    holder = subprocess.Popen(["/bin/true"])
    identity = ComputeHolder(pid=holder.pid, start_time=stat_start_time(holder.pid))
    holder.wait(WAIT_TIMEOUT_S)
    directory = root / ".tai-sandbox" / f"{key}.0123"
    directory.mkdir(parents=True)
    markers = ComputeMarkers(workspace_key=key, row_id=f"sbx-{key}", durability="ephemeral", network="egress")
    await write_compute_record(directory, markers=markers, holder=identity)
    return directory


def stat_start_time(pid: int) -> int:
    """The start time of process ``pid``, in clock ticks since boot: the 22nd field of its ``stat``."""
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])


async def _reap_expired(sandbox: LocalSandbox, session: SandboxSession) -> list[str]:
    """Reap with the kit's clock moved past ``session``'s expiry."""
    expires_at = (await session.info()).expires_at
    assert expires_at is not None
    with moved_clock(sandbox, expires_at + timedelta(seconds=1)):
        return await sandbox.reap()


# -- registration ----------------------------------------------------------------


def test_import_registers_the_provider(stub_app: Any) -> None:
    assert stub_app.sandboxes.registered is LocalSandbox


# -- spec -> host subprocess -----------------------------------------------------


async def test_exec_uses_clean_env_not_host_environ(sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOST_ONLY_VAR", "host-value")
    session = await sandbox.create_session(session_spec(env={"SPEC_VAR": SecretStr("spec-value")}))
    try:
        result = await session.exec(["printenv"], timeout_seconds=30)
        assert "HOST_ONLY_VAR" not in result.stdout, "the child inherited a host env var"
        assert "spec-value" in result.stdout, "spec.env was not the child's base env"
    finally:
        await session.destroy()


async def test_exec_feeds_and_half_closes_stdin(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        result = await session.exec(["cat"], stdin=b"piped-in", timeout_seconds=30)
        assert result.exit_code == 0
        assert result.stdout == "piped-in"
    finally:
        await session.destroy()


async def test_relative_cwd_escaping_workspace_raises(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        with pytest.raises(SandboxError):
            await session.exec(["pwd"], cwd="../..", timeout_seconds=30)
    finally:
        await session.destroy()


# -- durability -> host directory ------------------------------------------------


async def test_persistent_dir_survives_reap_and_adopt(sandbox: LocalSandbox, local_root: Path) -> None:
    first = await sandbox.create_session(session_spec(workspace_key="dur-keep", durability="persistent"))
    await first.put_file("kept.txt", b"survives")
    persistent_dir = local_root / "tai-sbx.dur-keep.workspace"
    assert persistent_dir.is_dir()

    reaped = await _reap_expired(sandbox, first)
    assert first.id in reaped
    assert persistent_dir.is_dir(), "reap removed a persistent workspace"
    assert (persistent_dir / "kept.txt").read_bytes() == b"survives"

    # A second create on the same key adopts the existing dir (no wipe, no second dir).
    second = await sandbox.create_session(session_spec(workspace_key="dur-keep", durability="persistent"))
    try:
        assert await second.get_file("kept.txt") == b"survives"
    finally:
        await second.destroy()


async def test_ephemeral_dir_gone_after_reap(sandbox: LocalSandbox, local_root: Path) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="dur-scratch", durability="ephemeral"))
    [compute] = _compute_dirs(local_root, "dur-scratch")
    assert (compute / "scratch" / "workspace").is_dir()

    await _reap_expired(sandbox, session)
    assert _compute_dirs(local_root, "dur-scratch") == [], "the session's compute directory outlived it"
    assert not compute.exists(), "an ephemeral workspace outlived its session"


async def test_an_ephemeral_create_lands_on_a_fresh_scratch_inside_its_compute_directory(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    first = await sandbox.create_session(session_spec(workspace_key="eph-key"))
    await first.put_file("left.txt", b"first")
    [first_compute] = _compute_dirs(local_root, "eph-key")
    await first.destroy()
    second = await sandbox.create_session(session_spec(workspace_key="eph-key"))
    try:
        [second_compute] = _compute_dirs(local_root, "eph-key")
        assert second_compute != first_compute
        assert not first_compute.exists()
        assert list((second_compute / "scratch" / "workspace").iterdir()) == []
        with pytest.raises(SandboxError):
            await second.get_file("left.txt")
    finally:
        await second.destroy()


@pytest.mark.parametrize(
    ("definition", "refusal"),
    [
        (
            PreparedEnvironment(image="host", home_path="/home/user"),
            "this provider runs the platform's images; a custom image is not a facet it can honour",
        ),
        (
            PreparedEnvironment(
                base_image="host", packages=PreparedEnvironmentPackages(apt=["curl"]), home_path="/home/user"
            ),
            "this provider materialises a cached directory and cannot install apt packages; "
            "the base image carries them",
        ),
    ],
    ids=["custom-image", "apt"],
)
async def test_a_prepare_the_directory_form_does_not_honour_is_refused_naming_the_facet_with_nothing_made(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, definition: PreparedEnvironment, refusal: str
) -> None:
    with pytest.raises(SandboxSpecRejectedError, match=f"^{re.escape(refusal)}$"):
        await sandbox.prepare_environment(definition)
    assert list(local_root.iterdir()) == []
    assert fake_host.unshare_calls() == []


async def test_a_destroy_from_another_worker_ends_the_compute_and_removes_the_workspace(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="peer-destroy", durability="persistent"))

    await local_sandbox().destroy_session(session.id)

    assert await sandbox.session_ledger.read_row(session.id) is None
    assert _compute_dirs(local_root, "peer-destroy") == []
    assert sorted(path.name for path in local_root.iterdir()) == [".tai-sandbox"]


async def test_a_sleep_ends_the_compute_and_a_wake_comes_up_over_the_kept_workspace(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="slept", durability="persistent"))
    await session.put_file("kept.txt", b"survives")

    await sandbox.sleep_session(session.id)

    assert (await session.info()).state == "asleep"
    assert _compute_dirs(local_root, "slept") == []
    woken = await sandbox.create_session(session_spec(workspace_key="slept", durability="persistent"))
    try:
        assert woken.id == session.id
        assert await woken.get_file("kept.txt") == b"survives"
    finally:
        await woken.destroy()


async def test_idempotent_adopt_keeps_existing_file(sandbox: LocalSandbox, local_root: Path) -> None:
    first = await sandbox.create_session(session_spec(workspace_key="adopt", durability="persistent"))
    await first.put_file("pre.txt", b"pre-existing")

    await first.destroy(remove_workspace=False)

    second = await sandbox.create_session(session_spec(workspace_key="adopt", durability="persistent"))
    try:
        assert await second.get_file("pre.txt") == b"pre-existing"
        assert sorted(path.name for path in local_root.iterdir()) == [
            ".tai-sandbox",
            "tai-sbx.adopt.home",
            "tai-sbx.adopt.workspace",
        ]
    finally:
        await second.destroy()


async def test_unwritable_root_raises_naming_root(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_new_entries_in(monkeypatch, local_root)
    with pytest.raises(SandboxError) as excinfo:
        await sandbox.create_session(session_spec(workspace_key="denied", durability="persistent"))
    assert str(local_root) in str(excinfo.value), "the error did not name the configured root"


# -- capability rejection --------------------------------------------------------


@pytest.mark.parametrize("isolation", ["container", "vm"])
async def test_isolation_above_none_rejected(sandbox: LocalSandbox, isolation: str) -> None:
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(isolation=isolation))


async def test_a_prepare_at_a_floor_above_none_is_refused_with_no_package_installed(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, stand_in_path: str
) -> None:
    sandbox.bind_policy(permissive_policy().model_copy(update={"isolation": "container"}))
    definition = PreparedEnvironment(
        base_image="host", packages=PreparedEnvironmentPackages(pip=["alpha"]), home_path="/home/user"
    )
    with pytest.raises(SandboxSpecRejectedError, match=r"^this provider does not reach the isolation container$"):
        await sandbox.prepare_environment(definition)
    environments = local_root / ".tai-env"
    assert not environments.exists() or list(environments.iterdir()) == []
    assert fake_host.unshare_calls() == []


async def test_isolation_none_accepted(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec(isolation="none"))
    try:
        result = await session.exec(["printf", "ok"], timeout_seconds=30)
        assert result.stdout == "ok"
    finally:
        await session.destroy()


@pytest.mark.parametrize("network", ["none", "internal", "egress"])
async def test_each_tier_is_offered(sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch, network: str) -> None:
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("TAI_SANDBOX_INTERNAL_CIDRS", "10.0.0.0/8")
    reset_all_settings()
    session = await sandbox.create_session(session_spec(network=network))
    try:
        row = await sandbox.session_ledger.read_row(session.id)
        assert row is not None
        assert row.network == network
    finally:
        await session.destroy()


async def test_caps_rejected(sandbox: LocalSandbox) -> None:
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(cpu=1.0))
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(memory_mb=256))


async def test_a_disk_class_is_rejected_with_nothing_made(sandbox: LocalSandbox, local_root: Path) -> None:
    refusal = "this provider runs one disk class; a disk class is not a facet it can honour"
    with pytest.raises(SandboxSpecRejectedError, match=f"^{re.escape(refusal)}$"):
        await sandbox.create_session(session_spec(workspace_key="classed", durability="persistent", disk_class="fast"))
    assert list(local_root.iterdir()) == []


# -- secret hygiene --------------------------------------------------------------


async def test_secret_never_in_repr_or_error(sandbox: LocalSandbox) -> None:
    secret = "top-secret-value"
    session = await sandbox.create_session(session_spec(env={"CREDENTIAL": SecretStr(secret)}))
    try:
        assert secret not in repr(session)

        missing = await session.exec(["/nonexistent/binary-xyz"], timeout_seconds=30)
        assert missing.exit_code == 127
        assert secret not in missing.stderr

        with pytest.raises(SandboxExecTimeoutError) as timeout_err:
            await session.exec(["sleep", "5"], timeout_seconds=0.2)
        assert secret not in str(timeout_err.value)
    finally:
        await session.destroy()


# -- interactive exec ------------------------------------------------------------


async def test_interactive_exec_stream_and_lifetime(sandbox: LocalSandbox) -> None:
    from tai42_contract.sandbox import SandboxStreamChunk

    session = await sandbox.create_session(session_spec())
    try:
        handle = await session.exec_start(["cat"], timeout_seconds=30)
        await handle.write_stdin(b"echo-me\n")
        await handle.close_stdin()

        stdout = bytearray()
        exit_code: int | None = None
        async for item in handle.output:
            if isinstance(item, SandboxStreamChunk):
                if item.stream == "stdout":
                    stdout.extend(item.data)
            elif isinstance(item, SandboxStreamExit):
                exit_code = item.exit_code

        assert exit_code == 0
        assert b"echo-me" in bytes(stdout)

        await handle.kill()  # idempotent no-op after exit

        with pytest.raises(SandboxError):
            await handle.write_stdin(b"after-exit")
    finally:
        await session.destroy()


async def test_exec_timeout_kills_and_reports_lengths(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        with pytest.raises(SandboxExecTimeoutError) as excinfo:
            await session.exec(["sleep", "5"], timeout_seconds=0.2)
        err = excinfo.value
        assert isinstance(err.stdout_len, int)
        assert isinstance(err.stderr_len, int)
    finally:
        await session.destroy()


# -- file transfer ---------------------------------------------------------------


async def test_file_transfer_round_trip_and_containment(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        await session.put_file("dir/note.txt", b"contents")
        assert await session.get_file("dir/note.txt") == b"contents"

        with pytest.raises(SandboxError):
            await session.get_file("absent.txt")

        with pytest.raises(SandboxError):
            await session.put_file("../escape.txt", b"nope")

        with pytest.raises(SandboxError):
            await session.get_file("../../etc/passwd")
    finally:
        await session.destroy()


async def test_a_link_into_an_alias_of_the_workspace_root_is_refused_as_outside(
    sandbox: LocalSandbox, local_root: Path, tmp_path: Path
) -> None:
    """A link names its target by its own text: one that reaches the workspace through another host spelling of
    the root is outside the workspace, and nothing is read or written through it."""
    session = await sandbox.create_session(session_spec())
    try:
        await session.put_file("note.txt", b"inside")
        [compute] = _compute_dirs(local_root, "ws")
        workspace = compute / "scratch" / "workspace"
        alias = tmp_path / "alias"
        os.symlink(workspace, alias)
        os.symlink(os.path.join(alias, "note.txt"), workspace / "via")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"^path via leaves the workspace$"):
            await session.get_file("via")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"^path via leaves the workspace$"):
            await session.put_file("via", b"forged")
        assert await session.get_file("note.txt") == b"inside"
    finally:
        await session.destroy()


# -- teardown coherence ----------------------------------------------------------


async def test_destroy_removes_persistent_and_is_idempotent(sandbox: LocalSandbox, local_root: Path) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="teardown", durability="persistent"))
    disks = [local_root / "tai-sbx.teardown.workspace", local_root / "tai-sbx.teardown.home"]
    assert all(disk.is_dir() for disk in disks)

    await sandbox.destroy_session(session.id)
    assert [disk for disk in disks if disk.exists()] == [], "destroy did not remove the persistent disks"

    # Idempotent on an already-gone session/directory.
    await sandbox.destroy_session(session.id)


# -- the listing and the destroy of a listed object ---------------------------------


async def test_the_listing_names_a_live_session_s_compute_persistent_and_ephemeral(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    live = await sandbox.create_session(session_spec(workspace_key="eph-live"))
    persistent = await sandbox.create_session(session_spec(workspace_key="kept-ws", durability="persistent"))
    (local_root / ".tai-sandbox" / "no-record.0").mkdir()
    try:
        [ephemeral_compute] = _compute_dirs(local_root, "eph-live")
        [persistent_compute] = _compute_dirs(local_root, "kept-ws")
        listed = [obj for obj in await sandbox._list_objects() if isinstance(obj, ListedCompute)]
        assert sorted(
            (obj.workspace_key, obj.durability, obj.row_id, compute_directory_of(obj.provider_ref)) for obj in listed
        ) == [
            ("eph-live", "ephemeral", live.id, ephemeral_compute),
            ("kept-ws", "persistent", persistent.id, persistent_compute),
        ]
        assert [(await runtime_of(session)).id for session in (live, persistent)] == [
            str(ephemeral_compute),
            str(persistent_compute),
        ]
        assert not (local_root / ".tai-sandbox" / "no-record.0").exists(), "a directory with no record was kept"
    finally:
        await live.destroy()
        await persistent.destroy()


async def test_a_record_of_a_dead_holder_lists_nothing_and_its_compute_directory_is_removed(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    leftover = await _dead_holder_compute(local_root, "crashed-key")
    (leftover / "scratch-1").mkdir()

    assert await sandbox._list_objects() == []
    assert not leftover.exists()


async def test_the_listing_is_empty_with_no_control_directory_or_no_root(sandbox: LocalSandbox, tmp_path: Path) -> None:
    from tai42_kit.settings import reset_all_settings

    assert await sandbox._list_objects() == []
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SANDBOX_LOCAL_ROOT", str(tmp_path / "never-created"))
        reset_all_settings()
        try:
            assert await sandbox._list_objects() == []
        finally:
            reset_all_settings()


async def test_the_destroy_of_a_listed_object_removes_it_whole_with_its_scratch(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="eph-destroyed"))
    await session.put_file("residue.txt", b"x")
    [obj] = await sandbox._list_objects()
    assert isinstance(obj, ListedCompute)

    assert await sandbox._destroy_compute(obj.provider_ref) is True
    assert await sandbox._destroy_compute(obj.provider_ref) is False

    assert not compute_directory_of(obj.provider_ref).exists()
    assert _compute_dirs(local_root, "eph-destroyed") == []
    await sandbox.destroy_session(session.id)


async def test_the_recovery_removes_a_dead_holder_s_compute_and_keeps_a_persistent_workspace(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    orphan_ws = local_root / "tai-sbx.orphaned.workspace"
    orphan_ws.mkdir()
    (orphan_ws / "data.txt").write_bytes(b"durable")
    leftover = await _dead_holder_compute(local_root, "crashed-key")

    acts = await sandbox.recover_orphans()

    assert orphan_ws.is_dir(), "a persistent workspace was not left in place"
    assert not leftover.exists(), "a dead holder's compute directory was not removed"
    assert acts == []


async def test_the_recovery_under_another_spelling_of_the_root_leaves_a_running_session_alone(
    sandbox: LocalSandbox, local_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_kit.settings import reset_all_settings

    session = await sandbox.create_session(session_spec(workspace_key="kept-ws", durability="persistent"))
    try:
        link = tmp_path / "link-root"
        link.symlink_to(local_root, target_is_directory=True)
        monkeypatch.setenv("SANDBOX_LOCAL_ROOT", str(link))
        reset_all_settings()

        acts = await sandbox.recover_orphans()

        assert acts == []
        row = await sandbox.session_ledger.read_row(session.id)
        assert row is not None
        [obj] = await sandbox._list_objects()
        assert isinstance(obj, ListedCompute)
        assert obj.provider_ref == row.provider_ref
        assert (await session.info()).state == "running"
        await session.exec(["true"], timeout_seconds=30)
    finally:
        await session.destroy()


# -- provider host-error branches ------------------------------------------------


async def test_an_unwritable_control_directory_names_root(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unwritable control directory makes the compute directory's ``mkdir`` fail, surfacing a
    typed error NAMING the configured root rather than a silent scratch downgrade."""
    control = local_root / ".tai-sandbox"
    control.mkdir()
    _refuse_new_entries_in(monkeypatch, control)
    with pytest.raises(SandboxError) as excinfo:
        await sandbox.create_session(session_spec(workspace_key="eph-denied", durability="ephemeral"))
    assert str(local_root) in str(excinfo.value), "the error did not name the configured root"


# -- absolute-path containment (the contract's, every provider's) ----------------


async def test_absolute_path_under_workspace_round_trips(sandbox: LocalSandbox) -> None:
    """An ABSOLUTE path built from ``workspace_path`` is accepted and round-trips
    through ``put_file`` / ``get_file`` — the contract's every-provider guarantee."""
    session = await sandbox.create_session(session_spec())
    try:
        abs_under = os.path.join(session.workspace_path, "nested", "note.txt")
        await session.put_file(abs_under, b"contained")
        assert await session.get_file(abs_under) == b"contained"
    finally:
        await session.destroy()


async def test_absolute_path_outside_workspace_refused(sandbox: LocalSandbox, tmp_path: Path) -> None:
    """An ABSOLUTE path resolving OUTSIDE the workspace is refused LOUDLY on both
    transfers — the contract's every-provider refusal, which on this host provider keeps
    a transfer off the host's own files."""
    session = await sandbox.create_session(session_spec())
    try:
        outside = str(tmp_path / "outside.txt")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"leaves the workspace$"):
            await session.put_file(outside, b"nope")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"leaves the workspace$"):
            await session.get_file("/etc/passwd")
    finally:
        await session.destroy()
