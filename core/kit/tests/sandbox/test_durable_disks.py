"""A key's durable disks: each made where it does not stand, those a failed make left removed, and each removed."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.sandbox import SandboxDisk, SandboxError, SandboxSessionSpec, SandboxSpecRejectedError

from tai42_kit.sandbox import SandboxDiskGoneError

from .seam_provider import BareSandbox, seam_spec


class _DiskSandbox(BareSandbox):
    """A provider of one disk's acts over a set of standing disks, each act failing where a test names it."""

    def __init__(self, standing: set[SandboxDisk] | None = None) -> None:
        super().__init__()
        self.standing: set[SandboxDisk] = set() if standing is None else set(standing)
        self.refusing = False
        self.failing_makes: dict[SandboxDisk, BaseException] = {}
        self.raced: set[SandboxDisk] = set()
        self.failing_removals: dict[SandboxDisk, Exception] = {}
        self.being_removed: set[SandboxDisk] = set()
        self.make_calls: list[tuple[str, SandboxDisk, SandboxSessionSpec]] = []

    async def _ready_for_disks(self, spec: SandboxSessionSpec) -> None:
        if self.refusing:
            raise SandboxSpecRejectedError("refused")

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        self.acts.append(("read disk", disk))
        if disk in self.being_removed:
            raise SandboxDiskGoneError(disk)
        return disk in self.standing

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        self.make_calls.append((workspace_key, disk, spec))
        self.acts.append(("make disk", disk))
        self.standing.add(disk)
        if disk in self.failing_makes:
            raise self.failing_makes[disk]
        return disk not in self.raced

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        self.acts.append(("remove disk", disk))
        if disk in self.failing_removals:
            raise self.failing_removals[disk]
        self.standing.discard(disk)


async def test_the_disks_that_do_not_stand_are_made_and_those_that_stand_are_left() -> None:
    sandbox = _DiskSandbox(standing={"workspace"})

    await sandbox._ensure_disks("ws-1", seam_spec())

    assert sandbox.standing == {"workspace", "home"}
    assert sandbox.acts == [("read disk", "workspace"), ("read disk", "home"), ("make disk", "home")]


async def test_each_disk_is_made_from_the_spec_of_the_create() -> None:
    sandbox = _DiskSandbox()
    spec = seam_spec()

    await sandbox._ensure_disks("ws-1", spec)

    assert [(key, disk) for key, disk, _ in sandbox.make_calls] == [("ws-1", "workspace"), ("ws-1", "home")]
    assert all(handed is spec for _, _, handed in sandbox.make_calls)


async def test_a_refusal_before_the_disks_reads_and_makes_none() -> None:
    sandbox = _DiskSandbox()
    sandbox.refusing = True

    with pytest.raises(SandboxSpecRejectedError):
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert sandbox.acts == []


async def test_a_failed_make_removes_the_disks_this_call_made_and_keeps_those_that_stood() -> None:
    sandbox = _DiskSandbox()
    sandbox.failing_makes["home"] = SandboxError("no room")

    with pytest.raises(SandboxError, match=r"^no room$"):
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert sandbox.standing == set()
    assert [act for act in sandbox.acts if act[0] == "remove disk"] == [
        ("remove disk", "workspace"),
        ("remove disk", "home"),
    ]


async def test_a_failed_make_over_a_standing_disk_keeps_it() -> None:
    sandbox = _DiskSandbox(standing={"workspace"})
    sandbox.failing_makes["home"] = SandboxError("no room")

    with pytest.raises(SandboxError, match=r"^no room$"):
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert sandbox.standing == {"workspace"}


async def test_a_cancelled_make_removes_the_disk_it_was_making() -> None:
    sandbox = _DiskSandbox()
    sandbox.failing_makes["workspace"] = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert sandbox.standing == set()


async def test_a_disk_another_create_made_first_is_kept_at_a_later_failure() -> None:
    sandbox = _DiskSandbox()
    sandbox.raced.add("workspace")
    sandbox.failing_makes["home"] = SandboxError("no room")

    with pytest.raises(SandboxError, match=r"^no room$"):
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert sandbox.standing == {"workspace"}


async def test_a_disk_being_removed_raises_from_its_read_and_the_disks_this_call_made_go() -> None:
    sandbox = _DiskSandbox()
    sandbox.being_removed.add("home")

    with pytest.raises(SandboxDiskGoneError) as gone:
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert gone.value.disk == "home"
    assert sandbox.standing == set()
    assert ("make disk", "home") not in sandbox.acts


async def test_a_failed_removal_of_a_made_disk_is_noted_on_the_make_s_failure() -> None:
    sandbox = _DiskSandbox()
    sandbox.failing_makes["home"] = SandboxError("no room")
    sandbox.failing_removals["workspace"] = SandboxError("in use")

    with pytest.raises(SandboxError) as raised:
        await sandbox._ensure_disks("ws-1", seam_spec())

    assert str(raised.value) == "no room"
    assert sandbox.standing == {"workspace"}
    assert raised.value.__notes__ == [
        f"the removal of the half-made disks of workspace ws-1 failed: {SandboxError('in use')!r}"
    ]


async def test_a_failed_removal_of_one_disk_leaves_the_other_removed_and_raises_with_no_note() -> None:
    sandbox = _DiskSandbox(standing={"workspace", "home"})
    sandbox.failing_removals["workspace"] = SandboxError("in use")

    with pytest.raises(SandboxError, match=r"^in use$") as raised:
        await sandbox._remove_disks("ws-1")

    assert sandbox.standing == {"workspace"}
    assert getattr(raised.value, "__notes__", []) == []


async def test_two_failed_removals_raise_the_first_with_the_second_noted_on_it() -> None:
    sandbox = _DiskSandbox(standing={"workspace", "home"})
    sandbox.failing_removals["workspace"] = SandboxError("in use")
    sandbox.failing_removals["home"] = SandboxError("locked")

    with pytest.raises(SandboxError) as raised:
        await sandbox._remove_disks("ws-1")

    assert str(raised.value) == "in use"
    assert raised.value.__notes__ == [f"also failed: {SandboxError('locked')!r}"]
