"""The disk checks of the sandbox conformance suite: one disk or two, sleep and wake, and ``remove_workspace``.

A spec that names no ``home_path`` has one disk; one that names it has the home as a second disk
the file verbs never serve — or the provider refuses the spec at create naming the facet. A
persistent session's disks survive its sleep, and the wake brings the compute up over them with
the new spec. ``remove_workspace`` removes the kept disks of a key no row holds and is refused
while a row holds it. A verb the config names refused is asserted refused in its item's place,
the key as before the call.
"""

from __future__ import annotations

from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import SandboxConformanceConfig, conformance_spec, expect_refused

_HOME_PATH = "/home/conformance"


async def check_one_disk_without_home_path(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A persistent spec naming no ``home_path`` runs on its one disk: nothing is missing."""
    session = await sandbox.create_session(
        conformance_spec(config, workspace_key="conf-disk-one", durability="persistent")
    )
    try:
        await session.put_file("one.txt", b"one disk")
        if await session.get_file("one.txt") != b"one disk":
            raise AssertionError("a one-disk session did not round-trip a file")
    finally:
        await session.destroy()


async def check_two_disks_with_home_path(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A spec naming a ``home_path`` gets the home as a second disk no file verb serves, or is refused naming it."""
    spec = conformance_spec(config, workspace_key="conf-disk-two", durability="persistent", home_path=_HOME_PATH)
    try:
        session = await sandbox.create_session(spec)
    except SandboxSpecRejectedError as refused:
        if "home_path" not in str(refused):
            raise AssertionError(f"a refused home_path spec does not name the facet: {refused}") from refused
        return
    try:
        await session.put_file("work.txt", b"workspace")
        try:
            await session.get_file(f"{_HOME_PATH}/.profile")
        except SandboxFileNotFoundError as served:
            raise AssertionError("a file verb reached the home disk") from served
        except SandboxError:
            pass
        else:
            raise AssertionError("a file verb served the home disk")
    finally:
        await session.destroy()


async def check_sleep_and_wake_with_the_new_spec(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A slept session keeps its disks and its row ``asleep``; the create over it is the wake, with the new spec."""
    spec = conformance_spec(config, workspace_key="conf-sleep", durability="persistent", labels={"turn": "one"})
    session = await sandbox.create_session(spec)
    await session.put_file("kept.txt", b"kept")
    if "sleep_session" in config.refused_verbs:
        try:
            await expect_refused(sandbox, "sleep_session", sandbox.sleep_session(session.id))
            if (await session.info()).state != "running":
                raise AssertionError("a refused sleep did not leave the session running")
            await session.exec(["true"], timeout_seconds=30)
            await session.touch()
        finally:
            await session.destroy()
        return
    await sandbox.sleep_session(session.id)
    await sandbox.sleep_session(session.id)  # idempotent on an asleep row
    slept = await (await sandbox.get_session(session.id)).info()
    if (slept.state, slept.state_cause, slept.state_detail) != ("asleep", "sleep", None):
        raise AssertionError(f"a slept session's row does not read asleep by its sleep: {slept}")
    listed = {info.id: info for info in await sandbox.list_sessions()}
    if listed[session.id].state_cause != "sleep":
        raise AssertionError("list_sessions does not carry the slept row's state_cause")
    woken = await sandbox.create_session(
        conformance_spec(config, workspace_key="conf-sleep", durability="persistent", labels={"turn": "two"})
    )
    try:
        if woken.id != session.id:
            raise AssertionError("the wake did not bring back the same ledger row")
        info = await woken.info()
        if info.state != "running" or info.labels != {"turn": "two"}:
            raise AssertionError("the wake did not apply the new spec")
        if (info.state_cause, info.state_detail) != (None, None):
            raise AssertionError("the wake did not clear the row's state_cause and state_detail")
        if await woken.get_file("kept.txt") != b"kept":
            raise AssertionError("a slept session's disk did not survive its sleep")
    finally:
        await woken.destroy()


async def check_remove_workspace(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``remove_workspace`` removes a rowless key's kept disks, idempotently, and is refused while a row holds it."""
    key = "conf-remove"
    session = await sandbox.create_session(conformance_spec(config, workspace_key=key, durability="persistent"))
    try:
        await sandbox.remove_workspace(key)
    except SandboxWorkspaceHeldError as refused:
        if str(refused) != f"a session is up on workspace {key}":
            raise AssertionError(
                f"a refused remove_workspace does not carry the contract's text: {refused}"
            ) from refused
    except SandboxVerbNotSupportedError:
        if "remove_workspace" not in config.refused_verbs:
            raise
    else:
        raise AssertionError("remove_workspace was not refused while a row holds the key")
    await session.put_file("gone.txt", b"gone")
    await session.destroy(remove_workspace=False)
    if "remove_workspace" in config.refused_verbs:
        await expect_refused(sandbox, "remove_workspace", sandbox.remove_workspace(key))
        again = await sandbox.create_session(conformance_spec(config, workspace_key=key, durability="persistent"))
        await again.destroy()
        return
    await sandbox.remove_workspace(key)
    await sandbox.remove_workspace(key)  # idempotent on a key with no disks
    fresh = await sandbox.create_session(conformance_spec(config, workspace_key=key, durability="persistent"))
    try:
        try:
            await fresh.get_file("gone.txt")
        except SandboxFileNotFoundError:
            pass
        else:
            raise AssertionError("remove_workspace left the key's disk")
    finally:
        await fresh.destroy()
