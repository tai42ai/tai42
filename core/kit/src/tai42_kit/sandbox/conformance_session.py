"""The session-lifecycle checks of the sandbox conformance suite.

Each check drives a live :class:`~tai42_kit.sandbox.base.ManagedSandbox` through one part of a
session's life every consumer relies on: the facets offered, file transfer, ``list_dir`` and the directory form of a
transfer (or their refusal where the config names them), workspace-path resolution, the
consumer-label round-trip, ``touch``'s keep-alive, a persistent session's disks surviving its
reap and an ephemeral one's one disk dying with it, the TTL reap and an idempotent ``destroy_session``, the
loud rejection of a spec the provider cannot honor, and two sessions executing at once, each in
its own workspace.
"""

from __future__ import annotations

import asyncio
import io
import tarfile
from datetime import timedelta

from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxSessionNotFoundError,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    EMPTY_TAR,
    SandboxConformanceConfig,
    conformance_spec,
    expect_file_as_put,
    expect_refused,
    make_symbolic_link,
    moved_clock,
    peer_of,
    persistent_spec,
    runtime_of,
)
from tai42_kit.sandbox.conformance_key import drop_key, expect_home_file, write_home_file
from tai42_kit.sandbox.kit_session import KitSandboxSession


async def check_file_transfer(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``put_file`` / ``get_file`` round-trip a workspace-relative path, and a symbolic link to it reads its bytes.

    A miss raises a typed :class:`SandboxError`, and a path under a file, or at a symbolic link whose
    target lies under a file, is a miss (:class:`SandboxFileNotFoundError`); a
    directory read as a file raises :class:`SandboxIsADirectoryError`. Through a symbolic link to a
    directory on the path, a get reads the directory's file and a put writes into the directory.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:
        await session.put_file("note.txt", b"conf-bytes")
        await expect_file_as_put(
            session, "note.txt", b"conf-bytes", "a file put into the workspace did not come back as it was put"
        )
        await make_symbolic_link(session, "note.txt", "link.txt")
        await expect_file_as_put(
            session, "link.txt", b"conf-bytes", "get_file of a symbolic link did not read what it resolves to"
        )

        try:
            await session.get_file("absent.txt")
        except SandboxError:
            pass
        else:
            raise AssertionError("get_file on a miss did not raise a typed SandboxError")

        await session.put_file("afile", b"x")
        await _get_refusal(session, "afile/inner.txt", SandboxFileNotFoundError, "a path under a file")
        await make_symbolic_link(session, "afile/inner.txt", "dlink")
        await _get_refusal(session, "dlink", SandboxFileNotFoundError, "a link whose target lies under a file")

        await session.put_file("held/b.txt", b"b")
        await _get_refusal(session, "held", SandboxIsADirectoryError, "a directory")

        await make_symbolic_link(session, "held", "heldlink")
        if await session.get_file("heldlink/b.txt") != b"b":
            raise AssertionError("get_file through a symbolic link on the path did not read what it resolves to")
        await session.put_file("heldlink/c.txt", b"c")
        if await session.get_file("held/c.txt") != b"c":
            raise AssertionError("put_file through a symbolic link on the path did not write what it resolves to")
    finally:
        await session.destroy()


async def _get_refusal[E: SandboxError](session: KitSandboxSession, path: str, refusal: type[E], what: str) -> E:
    """The refusal ``get_file`` of ``path``, which is ``what``, raises: asserted to be of the class ``refusal``."""
    try:
        await session.get_file(path)
    except refusal as refused:
        return refused
    except SandboxError as exc:
        raise AssertionError(f"get_file of {what} raised {type(exc).__name__}, not {refusal.__name__}") from exc
    raise AssertionError(f"get_file of {what} did not raise {refusal.__name__}")


async def check_list_dir_and_directory_transfer(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``list_dir`` lists a workspace directory and a directory moves as a tar stream, or each is refused."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-dir"))
    try:
        await session.put_file("dir/a.txt", b"abc")
        if "list_dir" in config.refused_verbs:
            await expect_refused(sandbox, "list_dir", session.list_dir("dir"))
        else:
            entries = {entry.name: entry for entry in await session.list_dir("dir")}
            if "a.txt" not in entries or entries["a.txt"].kind != "file" or entries["a.txt"].bytes != 3:
                raise AssertionError("list_dir did not report the directory's file")
        if "directory_transfer" in config.refused_verbs:
            await expect_refused(sandbox, "directory_transfer", session.get_file("dir", directory=True))
            await expect_refused(sandbox, "directory_transfer", session.put_file("copy", EMPTY_TAR, directory=True))
            return
        stream = await session.get_file("dir", directory=True)
        with tarfile.open(fileobj=io.BytesIO(stream)) as archive:
            names = {member.name.removeprefix("./") for member in archive.getmembers() if member.isfile()}
        if "a.txt" not in names:
            raise AssertionError("a directory's tar stream did not carry its file")
        await session.put_file("copy", stream, directory=True)
        await expect_file_as_put(session, "copy/a.txt", b"abc", "a directory put as a tar stream did not land")
    finally:
        await session.destroy()


async def check_workspace_path(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``session.workspace_path`` equals ``info().workspace_path``.

    A relative ``cwd`` resolves UNDER the workspace root.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:
        info = await session.info()
        if session.workspace_path != info.workspace_path:
            raise AssertionError("workspace_path did not round-trip through info()")

        default_cwd = await session.exec(["pwd"], timeout_seconds=30)
        if default_cwd.stdout.strip() != session.workspace_path:
            raise AssertionError("unset cwd did not default to workspace_path")

        await session.put_file("sub/nested.txt", b"nested")
        nested_cwd = await session.exec(["pwd"], cwd="sub", timeout_seconds=30)
        if not (nested_cwd.stdout.strip().startswith(session.workspace_path)):
            raise AssertionError("a relative cwd did not resolve under workspace_path")
    finally:
        await session.destroy()


async def check_labels_round_trip(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A consumer's labels round-trip exactly through ``info().labels``.

    The reserved ``tai42.sandbox`` markers stay on the runtime resource and never leak back to
    the consumer, and the requested ``image`` is surfaced on ``info()``.
    """
    session = await sandbox.create_session(conformance_spec(config, labels={"team": "conf"}))
    try:
        info = await session.info()
        if info.labels != {"team": "conf"}:
            raise AssertionError("consumer labels did not round-trip through info()")
        if info.image != config.image:
            raise AssertionError("the requested image was not surfaced on info()")
    finally:
        await session.destroy()


async def check_touch_extends(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``touch`` extends ``expires_at`` — the keep-alive turn."""
    session = await sandbox.create_session(conformance_spec(config))
    try:
        before = (await session.info()).expires_at
        await session.touch()
        after = (await session.info()).expires_at
        if before is None or after is None or after < before:
            raise AssertionError("touch did not extend expires_at")
    finally:
        await session.destroy()


async def check_capabilities(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The provider offers, on every worker, the facets its config says it supports."""
    for worker in (sandbox, peer_of(config)):
        offered = await worker.capabilities()
        if offered != config.supports:
            raise AssertionError(f"the provider offers {offered!r}, not what its config supports: {config.supports!r}")


async def check_persistent_survives_reap(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A persistent session's reap is its sleep: the next create wakes it over its workspace and its home."""
    key = "conf-persist"
    spec = persistent_spec(config, key)
    try:
        first = await sandbox.create_session(spec)
        await first.put_file("kept.txt", b"survives")
        await write_home_file(await runtime_of(first), "survives")
        await _expire_and_reap(sandbox, first.id)
        reaped = await sandbox.session_ledger.read_row(first.id)
        if reaped is None or reaped.state != "asleep":
            raise AssertionError(f"a persistent session's reap did not leave it asleep: {reaped}")
        woken = await sandbox.create_session(spec)
        if woken.id != first.id:
            raise AssertionError("the create after a persistent session's reap did not wake it")
        await expect_file_as_put(woken, "kept.txt", b"survives", "a persistent workspace did not survive reap")
        await expect_home_file(await runtime_of(woken), "survives", "a persistent home did not survive reap")
    finally:
        await drop_key(sandbox, key)


async def check_ephemeral_dies_with_its_session(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An ephemeral session's one disk, its workspace, dies at its reap."""
    spec = conformance_spec(config, workspace_key="conf-ephemeral")
    scratch = await sandbox.create_session(spec)
    await scratch.put_file("gone.txt", b"scratch")
    await _expire_and_reap(sandbox, scratch.id)

    replacement = await sandbox.create_session(spec)
    try:
        await replacement.get_file("gone.txt")
    except SandboxFileNotFoundError:
        pass
    else:
        raise AssertionError("an ephemeral workspace outlived its session")
    finally:
        await replacement.destroy()


async def check_reap_and_destroy(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A session past its ttl is reaped and gone; ``destroy_session`` is idempotent on an already-gone session."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-reap"))
    reaped = await _expire_and_reap(sandbox, session.id)
    if session.id not in reaped:
        raise AssertionError("an expired session was not reaped")

    try:
        await sandbox.get_session(session.id)
    except SandboxSessionNotFoundError:
        pass
    else:
        raise AssertionError("a reaped session was still resolvable")

    await sandbox.destroy_session(session.id)  # idempotent on already-gone


async def check_spec_rejection(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Every provider-declared reject spec is refused loudly at create."""
    for spec in config.reject_specs:
        try:
            await sandbox.create_session(spec)
        except SandboxSpecRejectedError:
            continue
        raise AssertionError(f"a spec the provider cannot honor was not rejected: {spec.workspace_key!r}")


async def check_two_sessions_at_once(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Two sessions execute at once, each in its own workspace."""
    first, second = await asyncio.gather(
        sandbox.create_session(conformance_spec(config, workspace_key="conf-two-a")),
        sandbox.create_session(conformance_spec(config, workspace_key="conf-two-b")),
    )
    try:
        await asyncio.gather(first.put_file("own.txt", b"a"), second.put_file("own.txt", b"b"))
        results = await asyncio.gather(
            first.exec(["sleep", "0.2"], timeout_seconds=30), second.exec(["sleep", "0.2"], timeout_seconds=30)
        )
        if any(result.exit_code != 0 for result in results):
            raise AssertionError("two sessions executing at once did not both run")
        shared = "two sessions at once shared a workspace"
        await expect_file_as_put(first, "own.txt", b"a", shared)
        await expect_file_as_put(second, "own.txt", b"b", shared)
    finally:
        await first.destroy()
        await second.destroy()


async def _expire_and_reap(sandbox: ManagedSandbox, session_id: str) -> list[str]:
    """Reap with the kit's clock moved past ``session_id``'s ``expires_at``, so the suite need not wait out a ttl."""
    info = await sandbox.get_session(session_id)
    expires_at = (await info.info()).expires_at
    if expires_at is None:
        raise AssertionError(f"session {session_id} has no TTL to expire")
    with moved_clock(sandbox, expires_at + timedelta(seconds=1)):
        return await sandbox.reap()
