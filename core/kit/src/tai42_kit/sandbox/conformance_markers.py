"""The disk-marker checks of the sandbox conformance suite: whose disks a create comes up over.

The first create of a key marks its two disks. A wake, and a create over the disks an ended session
left, read both markers first: where one is missing or another's, the create is refused naming the
first such disk and what it read, each time it is asked for, the key and the disks left as they
were. A disk that does not stand reads as one with no marker, and nothing is made in its place.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Literal

from tai42_contract.sandbox import SANDBOX_DISKS, SandboxDisk, SandboxDiskLostError, SandboxError, SandboxSessionSpec

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    expect_failure,
    expect_file_as_put,
    expect_refusal,
    persistent_spec,
    raising,
    runtime_of,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_key import (
    KeyState,
    compute_of_the_suite,
    drop_key,
    empty_disk,
    expect_home_file,
    expect_key_state,
    expect_no_compute,
    key_state,
    marker_on,
    read_on_disk,
    remove_on_disk,
    write_home_file,
    write_on_disk,
)
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.provider_seam import SandboxDiskGoneError
from tai42_kit.sandbox.session import ManagedSandboxSession

type _Door = Literal["wake", "adoption"]
type _Loss = Callable[[ManagedSandboxSession], Awaitable[None]]

_OTHER_MARKER = "conf-other-workspace"


async def check_the_first_create_marks_both_disks(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The create that makes a key's two disks marks each with the key, and a wake leaves the markers as they are."""
    key = "conf-mark"
    session = await sandbox.create_session(persistent_spec(config, key))
    try:
        await _expect_marked(session, "the first create")
        await sandbox.sleep_session(session.id)
        await _expect_marked(await sandbox.create_session(persistent_spec(config, key)), "a wake")
    finally:
        await sandbox.destroy_session(session.id)


async def _expect_marked(session: KitSandboxSession, what: str) -> None:
    runtime = await runtime_of(session)
    for disk in SANDBOX_DISKS:
        marker = await read_on_disk(runtime, marker_on(runtime, disk))
        if marker != f"{session.workspace_key}\n":
            raise AssertionError(f"{what} left the {disk} disk's marker reading {marker!r}")


async def check_a_wake_over_lost_disks(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake over a disk that is not the session's own is refused, its row left asleep."""
    await _check_door_over_lost_disks(sandbox, config, "wake")


async def check_an_adoption_of_lost_disks(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create over kept disks that are not the key's own is refused, the record of them left."""
    await _check_door_over_lost_disks(sandbox, config, "adoption")


async def _check_door_over_lost_disks(sandbox: ManagedSandbox, config: SandboxConformanceConfig, door: _Door) -> None:
    key = f"conf-lost-{door}"
    spec = persistent_spec(config, key)
    try:
        session = await sandbox.create_session(spec)
        for disk in SANDBOX_DISKS:
            for found, lose in _losses(disk):
                await session.put_file("kept.txt", b"kept")
                await write_home_file(await runtime_of(session), "kept")
                what = f"the {door} over a {disk} disk with {found}"
                session = await _lose_and_restore(sandbox, session, spec, door, disk, lose, found, what)
                clause = f"{what} did not leave the disks as they were"
                await expect_file_as_put(session, "kept.txt", b"kept", clause)
                await expect_home_file(await runtime_of(session), "kept", clause)
        for disk in SANDBOX_DISKS:
            what = f"the {door} over an emptied {disk} disk"
            lose = functools.partial(empty_disk, disk=disk)
            session = await _lose_and_restore(sandbox, session, spec, door, disk, lose, "no marker", what)
    finally:
        await drop_key(sandbox, key)


async def _lose_and_restore(
    sandbox: ManagedSandbox,
    session: KitSandboxSession,
    spec: SandboxSessionSpec,
    door: _Door,
    disk: SandboxDisk,
    lose: _Loss,
    found: str,
    what: str,
) -> KitSandboxSession:
    """``lose`` the ``disk`` of ``session``, assert its ``door`` refused over the marker ``found``, restore the marker.

    The refusal is asserted twice in turn, the key left as it was. Return the session that then
    comes up over the disks.
    """
    key = session.workspace_key
    await lose(await runtime_of(session))
    await _leave_for(sandbox, session, door)
    left = await key_state(sandbox, key)
    for _ in range(2):
        await expect_refusal(sandbox.create_session(spec), what, f"{disk} lost: {found}", refusal=SandboxDiskLostError)
        await expect_key_state(sandbox, key, left, what)
        await expect_no_compute(sandbox, key, what)
    async with compute_of_the_suite(sandbox, spec) as own:
        await write_on_disk(own, marker_on(own, disk), f"{key}\n")
    return await sandbox.create_session(spec)


def _losses(disk: SandboxDisk) -> tuple[tuple[str, _Loss], ...]:
    """Each way ``disk`` stops being the session's own, its content kept: what its marker then reads, and the act."""

    async def remove_marker(runtime: ManagedSandboxSession) -> None:
        await remove_on_disk(runtime, marker_on(runtime, disk))

    async def clear_marker(runtime: ManagedSandboxSession) -> None:
        await write_on_disk(runtime, marker_on(runtime, disk), "")

    async def rewrite_marker(runtime: ManagedSandboxSession) -> None:
        await write_on_disk(runtime, marker_on(runtime, disk), f"{_OTHER_MARKER}\n")

    return (
        ("no marker", remove_marker),
        ("no marker", clear_marker),
        (f"marker of {_OTHER_MARKER}", rewrite_marker),
    )


async def _leave_for(sandbox: ManagedSandbox, session: KitSandboxSession, door: _Door) -> None:
    """End ``session`` so that the next create on its key is ``door``."""
    if door == "wake":
        await sandbox.sleep_session(session.id)
    else:
        await session.destroy(remove_workspace=False)


async def check_creates_over_removed_disks(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake and an adoption over disks removed outside the platform are refused, and make none in their place."""
    doors: tuple[_Door, ...] = ("wake", "adoption")
    for door in doors:
        key = f"conf-gone-{door}"
        spec = persistent_spec(config, key)
        what = f"the {door} over removed disks"
        try:
            await _leave_for(sandbox, await sandbox.create_session(spec), door)
            await sandbox._remove_disks(key)
            left = await key_state(sandbox, key)
            await expect_refusal(
                sandbox.create_session(spec), what, "workspace lost: no marker", refusal=SandboxDiskLostError
            )
            await expect_key_state(sandbox, key, left, what)
            await expect_no_compute(sandbox, key, what)
            try:
                async with compute_of_the_suite(sandbox, spec):
                    pass
            except SandboxDiskGoneError:
                continue
            raise AssertionError(f"{what} made a disk, or a compute with none")
        finally:
            await drop_key(sandbox, key)


async def check_a_first_create_stopped_before_its_markers(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A first create that fails once its disks stand records them kept, and the next create on the key is refused."""
    key = "conf-unmarked"
    spec = persistent_spec(config, key)
    failure = SandboxError("the conformance suite failed this compute")
    unmarked = KeyState(row=None, disks_kept=True)
    try:
        first = "a first create that failed once its disks stood"
        with wrapped_primitive(sandbox, "_create_compute", raising(failure)):
            await expect_failure(sandbox.create_session(spec), first, failure)
        await expect_key_state(sandbox, key, unmarked, first)
        retry = "a create over disks whose first create stopped before their markers"
        await expect_refusal(
            sandbox.create_session(spec), retry, "workspace lost: no marker", refusal=SandboxDiskLostError
        )
        await expect_key_state(sandbox, key, unmarked, retry)
        await sandbox.remove_workspace(key)
        await sandbox.create_session(spec)
    finally:
        await drop_key(sandbox, key)
