"""Unit tests for the direct/host provider — real host subprocesses, no engine.

Each test drives a genuine ``LocalSandbox`` over a temp workspace root and asserts
the spec→host-subprocess mapping, the clean-env / realpath-containment security
invariants, durability→host-dir mapping, loud rejection of what the direct mode
cannot enforce, and orphan recovery.
"""

from __future__ import annotations

import os
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    SandboxError,
    SandboxExecTimeoutError,
    SandboxPathOutsideWorkspaceError,
    SandboxSession,
    SandboxSpecRejectedError,
    SandboxStreamExit,
    SandboxVerbNotSupportedError,
)
from tai42_kit.sandbox import (
    ComputeHolder,
    ComputeMarkers,
    ListedCompute,
    compute_directory_of,
    write_compute_record,
)
from tai42_kit.sandbox.conformance_harness import EMPTY_TAR, moved_clock, runtime_of

import tai42_sandbox_local

from .conftest import local_sandbox, session_spec

LocalSandbox = tai42_sandbox_local.LocalSandbox


def _compute_dirs(root: Path, key: str) -> list[Path]:
    """The compute directories of ``key`` under the provider's control directory."""
    return sorted(path for path in (root / ".tai-sandbox").glob(f"{key}.*") if path.is_dir())


async def _dead_holder_compute(root: Path, key: str) -> Path:
    """A compute directory whose record names a holder that ran and ended: a crashed worker's leftover."""
    holder = subprocess.Popen(["true"])
    identity = ComputeHolder(pid=holder.pid, start_time=stat_start_time(holder.pid))
    holder.wait()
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


async def test_unset_cwd_defaults_to_workspace(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        result = await session.exec(["pwd"], timeout_seconds=30)
        assert result.stdout.strip() == session.workspace_path
    finally:
        await session.destroy()


async def test_relative_cwd_resolves_within_workspace(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        await session.put_file("sub/marker.txt", b"x")
        result = await session.exec(["pwd"], cwd="sub", timeout_seconds=30)
        assert result.stdout.strip().startswith(session.workspace_path)
        assert result.stdout.strip() == os.path.join(session.workspace_path, "sub")
    finally:
        await session.destroy()


async def test_relative_cwd_escaping_workspace_raises(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec())
    try:
        with pytest.raises(SandboxError):
            await session.exec(["pwd"], cwd="../..", timeout_seconds=30)
    finally:
        await session.destroy()


async def test_absolute_cwd_runs_as_given(sandbox: LocalSandbox, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    session = await sandbox.create_session(session_spec())
    try:
        # isolation="none" -> the subprocess already has full host reach, so an
        # absolute cwd is allowed as given (no containment gain claimed).
        result = await session.exec(["pwd"], cwd=str(outside), timeout_seconds=30)
        assert result.exit_code == 0
        assert result.stdout.strip() == os.path.realpath(str(outside))
    finally:
        await session.destroy()


# -- durability -> host directory ------------------------------------------------


async def test_persistent_dir_survives_reap_and_adopt(sandbox: LocalSandbox, local_root: Path) -> None:
    first = await sandbox.create_session(session_spec(workspace_key="dur-keep", durability="persistent"))
    await first.put_file("kept.txt", b"survives")
    persistent_dir = local_root / "dur-keep"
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
    scratch = session.workspace_path
    assert os.path.isdir(scratch)

    await _reap_expired(sandbox, session)
    assert not os.path.exists(scratch), "an ephemeral workspace outlived its session"
    assert _compute_dirs(local_root, "dur-scratch") == [], "the session's compute directory outlived it"


async def test_an_ephemeral_create_lands_on_a_fresh_scratch_inside_its_compute_directory(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    first = await sandbox.create_session(session_spec(workspace_key="eph-key"))
    first_path = first.workspace_path
    [first_compute] = _compute_dirs(local_root, "eph-key")
    await first.destroy()
    second = await sandbox.create_session(session_spec(workspace_key="eph-key"))
    try:
        [second_compute] = _compute_dirs(local_root, "eph-key")
        assert os.path.dirname(first_path) == os.path.realpath(first_compute)
        assert os.path.dirname(second.workspace_path) == os.path.realpath(second_compute)
        assert second_compute != first_compute
        assert second.workspace_path != first_path
    finally:
        await second.destroy()


@pytest.mark.parametrize("durability", ["persistent", "ephemeral"])
async def test_a_spec_naming_home_path_is_refused_naming_the_facet_with_nothing_made(
    sandbox: LocalSandbox, local_root: Path, durability: str
) -> None:
    with pytest.raises(SandboxSpecRejectedError, match=r"^provider cannot honor home_path '/home/user': "):
        await sandbox.create_session(session_spec(workspace_key="with-home", durability=durability))
    assert list(local_root.iterdir()) == []
    assert await sandbox.list_sessions() == []


@pytest.mark.parametrize(
    "verb",
    ["list_dir", "put_file(directory=True)", "prepare_environment"],
)
async def test_each_verb_this_provider_lacks_is_refused_naming_it_with_the_session_as_before(
    sandbox: LocalSandbox, verb: str
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="refusing", durability="persistent"))
    try:
        calls = {
            "list_dir": lambda: session.list_dir("."),
            "put_file(directory=True)": lambda: session.put_file(".", EMPTY_TAR, directory=True),
            "prepare_environment": lambda: sandbox.prepare_environment(
                PreparedEnvironment(image="host", home_path="/home/user")
            ),
        }
        with pytest.raises(SandboxVerbNotSupportedError, match=r"not supported by LocalSandbox$") as refused:
            await calls[verb]()
        assert refused.value.verb == verb
        info = await session.info()
        assert info.state == "running"
        await session.exec(["true"], timeout_seconds=30)
    finally:
        await session.destroy()


async def test_a_destroy_from_another_worker_ends_the_compute_and_removes_the_workspace(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="peer-destroy", durability="persistent"))

    await local_sandbox().destroy_session(session.id)

    assert await sandbox.session_ledger.read_row(session.id) is None
    assert _compute_dirs(local_root, "peer-destroy") == []
    assert not (local_root / "peer-destroy").exists()
    assert not (local_root / ".tai-sandbox" / "peer-destroy.json").exists()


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
        assert first.workspace_path == second.workspace_path, "adopt produced a second directory"
        assert await second.get_file("pre.txt") == b"pre-existing"
        # Exactly one directory for the key.
        assert (local_root / "adopt").is_dir()
    finally:
        await second.destroy()


async def test_image_recorded_in_sidecar(sandbox: LocalSandbox, local_root: Path) -> None:
    import json

    session = await sandbox.create_session(
        session_spec(workspace_key="img", durability="persistent", image="registry.example/app@sha256:abc")
    )
    try:
        sidecar = local_root / ".tai-sandbox" / "img.json"
        assert sidecar.is_file()
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        assert payload["image"] == "registry.example/app@sha256:abc"
        assert payload["durability"] == "persistent"
    finally:
        await session.destroy()


async def test_unwritable_root_raises_naming_root(sandbox: LocalSandbox, local_root: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permission bits")
    os.chmod(local_root, 0o500)
    try:
        with pytest.raises(SandboxError) as excinfo:
            await sandbox.create_session(session_spec(workspace_key="denied", durability="persistent"))
        assert str(local_root) in str(excinfo.value), "the error did not name the configured root"
    finally:
        os.chmod(local_root, 0o700)


# -- capability rejection --------------------------------------------------------


@pytest.mark.parametrize("isolation", ["container", "vm"])
async def test_isolation_above_none_rejected(sandbox: LocalSandbox, isolation: str) -> None:
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(isolation=isolation))


async def test_isolation_none_accepted(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec(isolation="none"))
    try:
        result = await session.exec(["printf", "ok"], timeout_seconds=30)
        assert result.stdout == "ok"
    finally:
        await session.destroy()


@pytest.mark.parametrize("network", ["none", "internal"])
async def test_network_below_egress_rejected(sandbox: LocalSandbox, network: str) -> None:
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(network=network))


async def test_caps_rejected(sandbox: LocalSandbox) -> None:
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(cpu=1.0))
    with pytest.raises(SandboxSpecRejectedError):
        await sandbox.create_session(session_spec(memory_mb=256))


# -- secret hygiene --------------------------------------------------------------


async def test_secret_never_in_repr_or_error(sandbox: LocalSandbox) -> None:
    secret = "top-secret-value"
    session = await sandbox.create_session(session_spec(env={"CREDENTIAL": SecretStr(secret)}))
    try:
        assert secret not in repr(session)

        with pytest.raises(SandboxError) as spawn_err:
            await session.exec(["/nonexistent/binary-xyz"], timeout_seconds=30)
        assert secret not in str(spawn_err.value)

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
    sandbox: LocalSandbox, tmp_path: Path
) -> None:
    """A link names its target by its own text: one that reaches the workspace through another host spelling of
    the root is outside the workspace, and nothing is read or written through it."""
    session = await sandbox.create_session(session_spec())
    try:
        await session.put_file("note.txt", b"inside")
        alias = tmp_path / "alias"
        os.symlink(session.workspace_path, alias)
        os.symlink(os.path.join(alias, "note.txt"), os.path.join(session.workspace_path, "via"))
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"^path 'via' escapes the workspace root"):
            await session.get_file("via")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"^path 'via' escapes the workspace root"):
            await session.put_file("via", b"forged")
        assert await session.get_file("note.txt") == b"inside"
    finally:
        await session.destroy()


# -- teardown coherence ----------------------------------------------------------


async def test_destroy_removes_persistent_and_is_idempotent(sandbox: LocalSandbox, local_root: Path) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="teardown", durability="persistent"))
    persistent_dir = local_root / "teardown"
    sidecar = local_root / ".tai-sandbox" / "teardown.json"
    assert persistent_dir.is_dir()
    assert sidecar.is_file()

    await sandbox.destroy_session(session.id)
    assert not persistent_dir.exists(), "destroy did not remove the persistent workspace"
    assert not sidecar.exists(), "destroy did not remove the sidecar"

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
        assert (local_root / ".tai-sandbox" / "no-record.0").is_dir(), "a directory with no record was removed"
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


async def test_the_destroy_of_a_listed_object_ends_its_execs_and_removes_it_whole_with_its_scratch(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="eph-destroyed"))
    await session.put_file("residue.txt", b"x")
    handle = await session.exec_start(["sleep", "60"], timeout_seconds=60)
    [obj] = await sandbox._list_objects()
    assert isinstance(obj, ListedCompute)

    assert await sandbox._destroy_compute(obj.provider_ref) is True
    assert await sandbox._destroy_compute(obj.provider_ref) is False

    assert not compute_directory_of(obj.provider_ref).exists()
    assert not os.path.exists(session.workspace_path)
    ended = [item async for item in handle.output if isinstance(item, SandboxStreamExit)]
    assert ended, "the destroy of the listed object left its exec running"
    assert ended[-1].exit_code != 0
    await sandbox.destroy_session(session.id)


async def test_the_recovery_removes_a_dead_holder_s_compute_and_keeps_a_persistent_workspace(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    orphan_ws = local_root / "orphaned"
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


async def test_an_unwritable_control_directory_names_root(sandbox: LocalSandbox, local_root: Path) -> None:
    """An unwritable control directory makes the compute directory's ``mkdir`` fail, surfacing a
    typed error NAMING the configured root rather than a silent scratch downgrade."""
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permission bits")
    control = local_root / ".tai-sandbox"
    control.mkdir()
    os.chmod(control, 0o500)
    try:
        with pytest.raises(SandboxError) as excinfo:
            await sandbox.create_session(session_spec(workspace_key="eph-denied", durability="ephemeral"))
        assert str(local_root) in str(excinfo.value), "the error did not name the configured root"
    finally:
        os.chmod(control, 0o700)


async def test_ephemeral_mkdtemp_failure_names_root_and_removes_the_compute_directory(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    def refused(*args: object, **kwargs: object) -> str:
        raise PermissionError("scratch refused")

    monkeypatch.setattr(tempfile, "mkdtemp", refused)
    with pytest.raises(SandboxError) as excinfo:
        await sandbox.create_session(session_spec(workspace_key="eph-denied", durability="ephemeral"))
    assert str(local_root) in str(excinfo.value), "the error did not name the configured root"
    assert _compute_dirs(local_root, "eph-denied") == []


async def test_sidecar_write_failure_names_root(sandbox: LocalSandbox, local_root: Path) -> None:
    """An unwritable sidecar dir makes the sidecar open fail, surfacing a typed error
    NAMING the configured root."""
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permission bits")
    sidecar_dir = local_root / ".tai-sandbox"
    sidecar_dir.mkdir()
    os.chmod(sidecar_dir, 0o500)
    try:
        with pytest.raises(SandboxError) as excinfo:
            await sandbox.create_session(session_spec(workspace_key="sc-denied", durability="persistent"))
        assert str(local_root) in str(excinfo.value), "the error did not name the configured root"
    finally:
        os.chmod(sidecar_dir, 0o700)


def test_remove_tree_non_miss_oserror_surfaces_typed(sandbox: LocalSandbox, tmp_path: Path) -> None:
    """A genuine (non-``FileNotFound``) rmtree failure raises a typed error NAMING the
    path; ``rmtree`` on a plain file raises ``NotADirectoryError``."""
    victim = tmp_path / "a-file"
    victim.write_bytes(b"x")
    with pytest.raises(SandboxError, match="failed to remove"):
        sandbox._remove_tree(str(victim))


def test_remove_file_non_miss_oserror_surfaces_typed(sandbox: LocalSandbox, tmp_path: Path) -> None:
    """A genuine (non-``FileNotFound``) remove failure raises a typed error NAMING the
    path; ``os.remove`` on a directory raises ``IsADirectoryError``."""
    victim = tmp_path / "a-dir"
    victim.mkdir()
    with pytest.raises(SandboxError, match="failed to remove"):
        sandbox._remove_file(str(victim))


# -- absolute-path containment pins (direct-host tightening) ---------------------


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
    transfers — on this host provider it would be a real host read/write (the permitted
    direct-host containment tightening)."""
    session = await sandbox.create_session(session_spec())
    try:
        outside = str(tmp_path / "outside.txt")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match="escapes the workspace root"):
            await session.put_file(outside, b"nope")
        with pytest.raises(SandboxPathOutsideWorkspaceError, match="escapes the workspace root"):
            await session.get_file("/etc/passwd")
    finally:
        await session.destroy()
