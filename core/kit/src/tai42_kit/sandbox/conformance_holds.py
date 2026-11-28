"""The key's-hold checks of the sandbox conformance suite: a create over a held key, the races and the aborts.

A create over a key follows one rule: a persistent spec over its persistent ``asleep`` row wakes
it; every other held key is refused — a ``running`` or ``creating`` row whatever its durability
and whoever created it, and a persistent row in any state to an ephemeral spec — so an ephemeral
session never shares a key. A slept row is woken on another worker while its last owner lives.
An act whose primitive raises leaves the key as its take found it; two creates on one new key
leave one row; a ``touch`` racing a reap, a sleep or a destroy lands before the act's take or
waits and reads again, never a done on a row that is not ``running``; a reader's handle's touch
is refused.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from datetime import timedelta

from tai42_contract.sandbox import (
    SandboxError,
    SandboxSession,
    SandboxSessionNotFoundError,
    SandboxSessionNotHeldError,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    delayed,
    moved_clock,
    peer_of,
    raising,
    wrapped_primitive,
)

_PRIMITIVE_ERROR = SandboxError("the conformance suite made this primitive raise")


async def _expect_held(create: Awaitable[SandboxSession], key: str, state: str = "up") -> None:
    try:
        session = await create
    except SandboxWorkspaceHeldError as refused:
        if str(refused) != f"a session is {state} on workspace {key}":
            raise AssertionError(f"a refused create does not carry the contract's text: {refused}") from refused
        return
    await session.destroy()
    raise AssertionError(f"a create over the held key {key} was not refused")


async def _expect_touch_refused(session: SandboxSession) -> None:
    try:
        await session.touch()
    except SandboxSessionNotFoundError:
        return
    raise AssertionError("a touch on a row that is not running was reported done")


async def _expect_primitive_error(call: Awaitable[object], what: str) -> None:
    try:
        await call
    except SandboxError as exc:
        if exc is not _PRIMITIVE_ERROR:
            raise
        return
    raise AssertionError(f"{what} whose primitive raised reported done")


async def check_create_over_a_held_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create over a ``running`` key is refused, on its creator's worker and on another, whatever the spec."""
    peer = peer_of(config)
    spec = conformance_spec(config, workspace_key="conf-held", durability="persistent")
    session = await sandbox.create_session(spec)
    try:
        await _expect_held(sandbox.create_session(spec), "conf-held")
        await _expect_held(peer.create_session(spec), "conf-held")
        await _expect_held(sandbox.create_session(conformance_spec(config, workspace_key="conf-held")), "conf-held")
        await session.exec(["true"], timeout_seconds=30)
    finally:
        await session.destroy()


async def check_ephemeral_cells(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An ephemeral session never shares a key; a persistent row refuses an ephemeral spec in each state."""
    live = await sandbox.create_session(conformance_spec(config, workspace_key="conf-eph"))
    try:
        await _expect_held(sandbox.create_session(conformance_spec(config, workspace_key="conf-eph")), "conf-eph")
        await _expect_held(
            sandbox.create_session(conformance_spec(config, workspace_key="conf-eph", durability="persistent")),
            "conf-eph",
        )
    finally:
        await live.destroy()

    persistent_spec = conformance_spec(config, workspace_key="conf-eph-p", durability="persistent")
    persistent = await sandbox.create_session(persistent_spec)
    try:
        await _expect_held(sandbox.create_session(conformance_spec(config, workspace_key="conf-eph-p")), "conf-eph-p")
        if "sleep_session" not in config.refused_verbs:
            await sandbox.sleep_session(persistent.id)
            await _expect_held(
                sandbox.create_session(conformance_spec(config, workspace_key="conf-eph-p")), "conf-eph-p", "asleep"
            )
    finally:
        await sandbox.destroy_session(persistent.id, remove_workspace=False)


async def check_two_creates_on_one_new_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Two creates on one new key at once leave exactly one row."""
    peer = peer_of(config)
    spec = conformance_spec(config, workspace_key="conf-race", durability="persistent")
    results = await asyncio.gather(sandbox.create_session(spec), peer.create_session(spec), return_exceptions=True)
    sessions = [result for result in results if isinstance(result, SandboxSession)]
    try:
        refused = [result for result in results if isinstance(result, SandboxWorkspaceHeldError)]
        if len(sessions) != 1 or len(refused) != 1:
            raise AssertionError(f"two creates on one new key did not leave one session: {results}")
        rows = [info for info in await sandbox.list_sessions() if info.workspace_key == "conf-race"]
        if len(rows) != 1:
            raise AssertionError("two creates on one new key left more than one row")
    finally:
        for session in sessions:
            await session.destroy()


async def check_a_slept_row_woken_on_another_worker(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A slept row is woken on another worker while its last owner lives: the same row, ``running`` there."""
    if "sleep_session" in config.refused_verbs:
        return
    peer = peer_of(config)
    spec = conformance_spec(config, workspace_key="conf-wake-peer", durability="persistent")
    owner = await sandbox.create_session(spec)
    await peer.sleep_session(owner.id)
    woken = await peer.create_session(spec)
    try:
        if woken.id != owner.id:
            raise AssertionError("a wake on another worker did not take the slept row")
        info = await owner.info()
        if (info.state, info.state_cause) != ("running", None):
            raise AssertionError(f"a row woken on another worker does not read running: {info}")
        await woken.exec(["true"], timeout_seconds=30)
    finally:
        await woken.destroy()


async def check_touch_against_a_reap(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A touch before the reap keeps the row; a touch after it finds the row gone."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-touch-reap"))
    expires_at = (await session.info()).expires_at
    if expires_at is None:
        raise AssertionError("a session with a TTL has no expires_at")
    with moved_clock(sandbox, expires_at + timedelta(seconds=1)):
        await session.touch()
        if session.id in await sandbox.reap():
            raise AssertionError("a reap ended a row a touch had just moved")
    with moved_clock(sandbox, expires_at + timedelta(days=1)):
        if session.id not in await sandbox.reap():
            raise AssertionError("an expired session was not reaped")
        await _expect_touch_refused(session)


async def check_touch_against_an_act_that_ends_the_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A touch racing a sleep or a destroy lands first or is refused; a reader's handle's touch is refused."""
    peer = peer_of(config)
    reader_case = await sandbox.create_session(conformance_spec(config, workspace_key="conf-touch-reader"))
    try:
        try:
            await (await peer.get_session(reader_case.id)).touch()
        except SandboxSessionNotHeldError as refused:
            if str(refused) != f"sandbox session {reader_case.id} is not held by this worker":
                raise AssertionError(f"a reader's touch does not carry the contract's text: {refused}") from refused
        else:
            raise AssertionError("a reader's handle's touch was reported done")
    finally:
        await reader_case.destroy()

    enders: list[tuple[str, str]] = [("conf-touch-destroy", "destroy")]
    if "sleep_session" not in config.refused_verbs:
        enders.append(("conf-touch-sleep", "sleep"))
    for key, act in enders:
        session = await sandbox.create_session(conformance_spec(config, workspace_key=key, durability="persistent"))
        try:
            ender = sandbox.sleep_session(session.id) if act == "sleep" else sandbox.destroy_session(session.id)
            touched, _ = await asyncio.gather(session.touch(), ender, return_exceptions=True)
            if touched is not None and not isinstance(touched, SandboxSessionNotFoundError):
                raise AssertionError(f"a touch racing a {act} raised what is not the gone-session refusal: {touched}")
            await _expect_touch_refused(session)
        finally:
            await sandbox.destroy_session(session.id, remove_workspace=True)


async def check_an_act_whose_primitive_raises(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A sleep, a wake and a ``remove_workspace`` whose primitive raises each leave the key as their take found it."""
    spec = conformance_spec(config, workspace_key="conf-abort", durability="persistent")
    session = await sandbox.create_session(spec)
    held = await session.exec_start(["cat"], timeout_seconds=60)
    try:
        with wrapped_primitive(sandbox, "_sleep_session_resources", raising(_PRIMITIVE_ERROR)):
            await _expect_primitive_error(sandbox.sleep_session(session.id), "a sleep")
        if (await session.info()).state != "running":
            raise AssertionError("a failed sleep did not leave the row running")
        await held.write_stdin(b"alive\n")
        await session.exec(["true"], timeout_seconds=30)
        await session.touch()
    finally:
        await held.kill()

    if "sleep_session" not in config.refused_verbs:
        await sandbox.sleep_session(session.id)
        with wrapped_primitive(sandbox, "_create_session_resources", raising(_PRIMITIVE_ERROR)):
            await _expect_primitive_error(sandbox.create_session(spec), "a wake")
        asleep = await sandbox.session_ledger.read_row(session.id)
        if asleep is None or asleep.state != "asleep" or asleep.holder or asleep.state_cause != "sleep":
            raise AssertionError("a failed wake did not leave the row asleep as its take found it")
    await sandbox.destroy_session(session.id, remove_workspace=True)

    with wrapped_primitive(sandbox, "_remove_workspace_disks", raising(_PRIMITIVE_ERROR)):
        await _expect_primitive_error(sandbox.remove_workspace("conf-abort-rm"), "a remove_workspace")
    created = await asyncio.wait_for(
        sandbox.create_session(conformance_spec(config, workspace_key="conf-abort-rm")), timeout=30
    )
    await created.destroy()


async def check_a_walk_and_a_create_on_one_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A walk and a create on one key at once never leave a ``running`` row over a destroyed object."""
    peer = peer_of(config)
    with wrapped_primitive(sandbox, "_create_session_resources", delayed(0.3)):
        create = asyncio.create_task(sandbox.create_session(conformance_spec(config, workspace_key="conf-walk")))
        while not create.done():
            await peer.recover_orphans()
            await asyncio.sleep(0.05)
        session = await create
    try:
        await session.exec(["true"], timeout_seconds=30)
        if not any(obj.workspace_key == "conf-walk" for obj in await sandbox._list_labelled_objects()):
            raise AssertionError("a walk destroyed the object of a create in flight")
    finally:
        await session.destroy()
