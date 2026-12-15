"""What the conformance suite reads and does on one workspace key past the verbs.

A check reads a key as the ledger holds it (:func:`key_state`) and as the provider lists it
(:func:`computes_on`), reaches the content of its two disks from inside a compute
(:func:`read_on_disk`, :func:`write_on_disk`, :func:`empty_disk`), and brings up a compute of the
suite's own through the provider's primitives (:func:`compute_of_the_suite`), which no ledger row
names. All of it goes through the seam every provider implements.
"""

from __future__ import annotations

import contextlib
import posixpath
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, cast

from tai42_contract.sandbox import ExecResult, SandboxSessionSpec

from tai42_kit.sandbox.conformance_harness import no_claim_to_lose, permissive_policy
from tai42_kit.sandbox.create_checks import resolve_spec
from tai42_kit.sandbox.disk_marker import disk_marker_paths
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.provider_seam import ListedCompute
from tai42_kit.sandbox.session_create import creating_row

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.session import ManagedSandboxSession

type Disk = Literal["workspace", "home"]

_ON_DISK_TIMEOUT_SECONDS = 30.0
_ON_DISK_OUTPUT_MAX_BYTES = 1 << 16

# The suite's own file of a home, at its root.
_HOME_FILE = "conf-home.txt"

# Removes every entry of the directory ``$1``, hidden ones too, and keeps the directory.
EMPTY_DIRECTORY_SCRIPT = 'for e in "$1"/* "$1"/.[!.]* "$1"/..?*; do rm -rf -- "$e" || exit 1; done'


@dataclass(frozen=True)
class KeyState:
    """A workspace key as the ledger holds it: its row, the instant of its last write aside, and its kept disks."""

    row: SessionRow | None
    disks_kept: bool


async def key_state(sandbox: ManagedSandbox, workspace_key: str) -> KeyState:
    """Read ``workspace_key`` from the ledger."""
    sessions = sandbox.session_ledger
    row = await sessions.read_workspace_row(workspace_key)
    async with sandbox._store.client() as redis:
        kept = await cast("Any", redis.exists(sessions._kept_key(workspace_key)))
    return KeyState(row=None if row is None else replace(row, updated_at=None), disks_kept=kept == 1)


async def expect_key_state(sandbox: ManagedSandbox, workspace_key: str, expected: KeyState, what: str) -> None:
    """Assert the ledger holds ``workspace_key`` as ``expected`` after ``what``."""
    found = await key_state(sandbox, workspace_key)
    if found != expected:
        raise AssertionError(f"{what} did not leave workspace {workspace_key} as {expected}: {found}")


async def forget_row(sandbox: ManagedSandbox, row_id: str, workspace_key: str) -> None:
    """Drop a row and its key's entries from the ledger, as a lost ledger would leave its object."""
    sessions = sandbox.session_ledger
    async with sandbox._store.client() as redis:
        await cast(
            "Any",
            redis.delete(
                sessions._row_key(row_id), sessions._index_key(workspace_key), sessions._kept_key(workspace_key)
            ),
        )
        await cast("Any", redis.srem(sessions._rows_key(), row_id))


async def drop_key(sandbox: ManagedSandbox, workspace_key: str) -> None:
    """End the session on the persistent ``workspace_key``, where one holds it, and remove the key's disks."""
    row = await sandbox.session_ledger.read_workspace_row(workspace_key)
    if row is not None:
        await sandbox.destroy_session(row.id)
    await sandbox.remove_workspace(workspace_key)


async def computes_on(sandbox: ManagedSandbox, workspace_key: str) -> list[ListedCompute]:
    """The computes the provider lists on ``workspace_key``."""
    return [
        listed
        for listed in await sandbox._list_objects()
        if isinstance(listed, ListedCompute) and listed.workspace_key == workspace_key
    ]


async def expect_no_compute(sandbox: ManagedSandbox, workspace_key: str, what: str) -> None:
    """Assert the provider lists no compute on ``workspace_key`` after ``what``."""
    standing = await computes_on(sandbox, workspace_key)
    if standing:
        raise AssertionError(f"{what} left a compute standing on workspace {workspace_key}: {standing}")


@contextlib.asynccontextmanager
async def compute_of_the_suite(
    sandbox: ManagedSandbox, spec: SandboxSessionSpec
) -> AsyncIterator[ManagedSandboxSession]:
    """A compute of ``spec`` brought up through the primitives for the block, which no ledger row names.

    A persistent ``spec`` comes up over its key's disks as they stand, their markers unread.
    """
    resolved = resolve_spec(spec, permissive_policy())
    row = creating_row(sandbox, resolved)
    provider_ref = await sandbox._create_compute(row, resolved, (), None, no_claim_to_lose)
    try:
        yield await sandbox._session(provider_ref, row)
    finally:
        await sandbox._destroy_compute(provider_ref)


# -- the content of the disks ------------------------------------------------


def disk_root(runtime: ManagedSandboxSession, disk: Disk) -> str:
    """The directory ``disk`` is at in the compute of ``runtime``."""
    return runtime.workspace_path if disk == "workspace" else runtime.home_path


def marker_on(runtime: ManagedSandboxSession, disk: Disk) -> str:
    """The path of the marker of ``disk`` in the compute of ``runtime``."""
    workspace, home = disk_marker_paths(workspace_path=runtime.workspace_path, home_path=runtime.home_path)
    return workspace if disk == "workspace" else home


async def _on_disk(runtime: ManagedSandboxSession, argv: Sequence[str], *, stdin: bytes | None = None) -> ExecResult:
    return await runtime._exec(
        argv,
        cwd=runtime.workspace_path,
        stdin=stdin,
        timeout_seconds=_ON_DISK_TIMEOUT_SECONDS,
        max_output_bytes=_ON_DISK_OUTPUT_MAX_BYTES,
    )


def _check_ran(result: ExecResult, act: str) -> None:
    if result.exit_code != 0:
        raise AssertionError(f"the suite could not {act} (exit {result.exit_code}): {result.stderr.strip()}")


async def read_on_disk(runtime: ManagedSandboxSession, path: str) -> str | None:
    """The text of the file at the absolute ``path`` in the compute, ``None`` where it cannot be read."""
    result = await _on_disk(runtime, ["cat", path])
    return result.stdout if result.exit_code == 0 else None


async def write_on_disk(runtime: ManagedSandboxSession, path: str, text: str) -> None:
    """Write ``text`` as the file at the absolute ``path`` in the compute."""
    _check_ran(await _on_disk(runtime, ["tee", path], stdin=text.encode()), f"write {path}")


async def remove_on_disk(runtime: ManagedSandboxSession, path: str) -> None:
    """Remove the file at the absolute ``path`` in the compute."""
    _check_ran(await _on_disk(runtime, ["rm", "-f", path]), f"remove {path}")


async def empty_disk(runtime: ManagedSandboxSession, disk: Disk) -> None:
    """Remove everything ``disk`` holds, its marker too."""
    root = disk_root(runtime, disk)
    _check_ran(await _on_disk(runtime, ["sh", "-c", EMPTY_DIRECTORY_SCRIPT, "sh", root]), f"empty {root}")


async def write_home_file(runtime: ManagedSandboxSession, text: str) -> None:
    """Write ``text`` as the suite's own file of the home."""
    await write_on_disk(runtime, posixpath.join(runtime.home_path, _HOME_FILE), text)


async def expect_home_file(runtime: ManagedSandboxSession, expected: str, clause: str) -> None:
    """Assert the home holds the suite's own file as ``expected``."""
    found = await read_on_disk(runtime, posixpath.join(runtime.home_path, _HOME_FILE))
    if found != expected:
        raise AssertionError(f"{clause}: the home's file reads {found!r}, not {expected!r}")


async def expect_no_home_file(runtime: ManagedSandboxSession, clause: str) -> None:
    """Assert the home holds no file of the suite's own."""
    if await read_on_disk(runtime, posixpath.join(runtime.home_path, _HOME_FILE)) is not None:
        raise AssertionError(clause)
