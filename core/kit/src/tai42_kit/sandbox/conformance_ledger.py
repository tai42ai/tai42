"""The ledger checks of the sandbox conformance suite: the durable ledger, the creating claim, each recovery case.

The ledger is durable: a second worker on it sees every row and gets a reader's handle, on which
every runtime act and ``touch`` are refused. A slow create renews its ``creating`` claim and is
never destroyed under its creator. The recovery's four cases: a ``running`` row whose compute
runs, persistent and ephemeral, is left alone with an exec in flight across the walk; a
``running`` row whose compute was ended behind the ledger's back (:func:`end_listed_objects`) is
made ``asleep`` with ``state_cause`` ``recovered`` and its finding where persistent and removed
where ephemeral; a compute with no row is destroyed, a persistent session's disks kept; a
``creating`` row whose claim lapsed is removed.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

from tai42_contract.sandbox import (
    ExecResult,
    SandboxFileNotFoundError,
    SandboxSessionNotFoundError,
    SandboxSessionNotHeldError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.claims import Hold, HoldKind, new_token
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    delayed,
    overridden_settings,
    peer_of,
    wrapped_primitive,
)
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import SessionRow

# The claim timeout of the slow-create case, and how much slower than it the create runs.
_SHORT_TIMEOUT_SECONDS = 0.6
_SLOW_SECONDS = 1.5

# The exec in flight across a walk: it writes its start file, then waits for its go file and ends.
_STARTED_FILE = "conf-in-flight.started"
_GO_FILE = "conf-in-flight.go"
_IN_FLIGHT_ARGV = (
    "sh",
    "-c",
    f": > {_STARTED_FILE}; while [ ! -e {_GO_FILE} ]; do sleep 0.05; done; echo done",
)


async def forget_row(sandbox: ManagedSandbox, row_id: str, workspace_key: str) -> None:
    """Drop a row, its key's entry and its hold from the ledger, as a lost ledger would leave its object."""
    sessions = sandbox.session_ledger
    async with sandbox._store.client() as redis:
        await cast(
            "Any",
            redis.delete(
                sessions._row_key(row_id), sessions._entry_key(workspace_key), sessions._hold_key(workspace_key)
            ),
        )
        await cast("Any", redis.srem(sessions._rows_key(), row_id))


async def check_durable_ledger(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A second worker sees the row and gets a reader's handle, refused every runtime act and ``touch``."""
    peer = peer_of(config)
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-durable"))
    try:
        if session.id not in {info.id for info in await peer.list_sessions()}:
            raise AssertionError("a second worker on the ledger did not see the row")
        reader = await peer.get_session(session.id)
        if (await reader.info()).state != "running":
            raise AssertionError("a reader's handle did not read the row")
        refused_acts = (
            reader.exec(["true"], timeout_seconds=30),
            reader.exec_start(["cat"], timeout_seconds=30),
            reader.put_file("x.txt", b"x"),
            reader.get_file("x.txt"),
            reader.list_dir("."),
            reader.touch(),
        )
        for act in refused_acts:
            try:
                await act
            except SandboxSessionNotHeldError:
                continue
            raise AssertionError("a reader's handle ran an act of the owner's")
    finally:
        await session.destroy()
    try:
        await peer.get_session(session.id)
    except SandboxSessionNotFoundError:
        return
    raise AssertionError("a destroyed session's row was still in the ledger")


async def check_creating_claim_renewed_through_a_slow_create(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A create slower than its claim's timeout renews the claim, and a walk meanwhile leaves it alone."""
    peer = peer_of(config)
    with (
        overridden_settings(sandbox, create_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
        overridden_settings(peer, create_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
        wrapped_primitive(sandbox, "_create_session_resources", delayed(_SLOW_SECONDS)),
    ):
        create = asyncio.create_task(sandbox.create_session(conformance_spec(config, workspace_key="conf-slow")))
        await asyncio.sleep(_SLOW_SECONDS / 2 + _SHORT_TIMEOUT_SECONDS)
        acts = await peer.recover_orphans()
        session = await create
    try:
        if any("conf-slow" in act for act in acts):
            raise AssertionError(f"a walk acted on a create in flight: {acts}")
        await session.exec(["true"], timeout_seconds=30)
    finally:
        await session.destroy()


async def end_listed_objects(sandbox: ManagedSandbox, session_id: str) -> None:
    """End the compute of ``session_id`` behind the ledger's back: its row stays ``running``, its listed objects ended.

    The suite's seam for a compute lost outside the platform: this worker's hold of the session is
    dropped and every object the listing names for the row's workspace key is destroyed.
    """
    row = await sandbox.session_ledger.read_row(session_id)
    if row is None:
        raise SandboxSessionNotFoundError(session_id)
    await sandbox.held_sessions.end(session_id)
    await sandbox._destroy_listed_objects(row.workspace_key)


async def _wait_until_started(session: KitSandboxSession, in_flight: asyncio.Task[ExecResult]) -> None:
    """Return once the exec ``in_flight`` has written its start file; fail where it ends first or within 30 s."""
    deadline = asyncio.get_running_loop().time() + 30
    while not await _has_file(session, _STARTED_FILE):
        if in_flight.done():
            raise AssertionError(f"the exec meant to be in flight across the walk ended first: {in_flight.result()}")
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the exec meant to be in flight across the walk did not start within 30 s")
        await asyncio.sleep(0.05)


async def _has_file(session: KitSandboxSession, path: str) -> bool:
    try:
        await session.get_file(path)
    except SandboxFileNotFoundError:
        return False
    return True


async def check_recovery_leaves_a_live_compute_alone(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A ``running`` row whose compute runs, persistent and ephemeral, is left alone by the walk.

    An exec in flight across the walk completes, the walk acts on nothing of its key, ``info``
    reads ``running`` and a second exec succeeds.
    """
    sessions = [
        await sandbox.create_session(conformance_spec(config, workspace_key=key, durability=durability))
        for key, durability in (("conf-live-p", "persistent"), ("conf-live-e", "ephemeral"))
    ]
    in_flight = [asyncio.create_task(session.exec(list(_IN_FLIGHT_ARGV), timeout_seconds=30)) for session in sessions]
    try:
        for session, task in zip(sessions, in_flight, strict=True):
            await _wait_until_started(session, task)
        acts = await sandbox.recover_orphans()
        for session, task in zip(sessions, in_flight, strict=True):
            key = (await session.info()).workspace_key
            if any(key in act for act in acts):
                raise AssertionError(f"the walk acted on the live session of workspace {key}: {acts}")
            if task.done():
                raise AssertionError(f"the exec in flight on workspace {key} ended across the walk: {task.result()}")
            await session.put_file(_GO_FILE, b"")
            finished = await task
            if (finished.exit_code, finished.stdout.strip()) != (0, "done"):
                raise AssertionError(f"the exec in flight on workspace {key} did not complete: {finished}")
            if (await session.info()).state != "running":
                raise AssertionError(f"the live session of workspace {key} did not read running after the walk")
            after = await session.exec(["true"], timeout_seconds=30)
            if after.exit_code != 0:
                raise AssertionError(f"an exec after the walk on workspace {key} failed: {after}")
    finally:
        for task in in_flight:
            task.cancel()
        await asyncio.gather(*in_flight, return_exceptions=True)
        for session in sessions:
            await session.destroy()


async def check_recovery_recovers_a_lost_compute(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A ``running`` row whose compute was ended behind the ledger's back is recovered.

    ``asleep`` with ``state_cause`` ``recovered`` and its finding where persistent; removed where
    ephemeral.
    """
    lost_persistent = await sandbox.create_session(
        conformance_spec(config, workspace_key="conf-lost-p", durability="persistent")
    )
    await end_listed_objects(sandbox, lost_persistent.id)
    lost_ephemeral = await sandbox.create_session(conformance_spec(config, workspace_key="conf-lost-e"))
    await end_listed_objects(sandbox, lost_ephemeral.id)
    acts = await sandbox.recover_orphans()
    try:
        slept = await (await sandbox.get_session(lost_persistent.id)).info()
        if (slept.state, slept.state_cause) != ("asleep", "recovered") or not slept.state_detail:
            raise AssertionError(f"a persistent running row with no object was not recovered asleep: {slept}")
        if slept.id not in {info.id for info in await sandbox.list_sessions() if info.state_cause == "recovered"}:
            raise AssertionError("list_sessions does not carry the recovered row's state_cause")
        try:
            await sandbox.get_session(lost_ephemeral.id)
        except SandboxSessionNotFoundError:
            pass
        else:
            raise AssertionError("an ephemeral running row with no object was not removed")
        for key in ("conf-lost-p", "conf-lost-e"):
            if not any(key in act for act in acts):
                raise AssertionError(f"the walk did not log its act on workspace {key}: {acts}")
    finally:
        await sandbox.destroy_session(lost_persistent.id, remove_workspace=False)


async def check_recovery_destroys_a_compute_with_no_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A compute with no row is destroyed."""
    rowless = await sandbox.create_session(conformance_spec(config, workspace_key="conf-rowless"))
    await _walk_over_a_compute_with_no_row(sandbox, rowless)


async def check_recovery_keeps_the_disks_of_a_compute_with_no_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A persistent session's compute with no row is destroyed, its disks kept for the next session on its key."""
    spec = conformance_spec(config, workspace_key="conf-rowless-kept", durability="persistent")
    rowless = await sandbox.create_session(spec)
    await rowless.put_file("kept.txt", b"kept")
    await _walk_over_a_compute_with_no_row(sandbox, rowless)
    again = await sandbox.create_session(spec)
    try:
        try:
            kept = await again.get_file("kept.txt")
        except SandboxFileNotFoundError:
            kept = None
        if kept != b"kept":
            raise AssertionError("the walk's destroy of a compute with no row did not keep its disks")
    finally:
        await again.destroy()


async def _walk_over_a_compute_with_no_row(sandbox: ManagedSandbox, session: KitSandboxSession) -> None:
    """Drop ``session``'s row and this worker's hold, walk, and require its compute destroyed and the act logged."""
    key = session.workspace_key
    await sandbox.held_sessions.end(session.id)
    await forget_row(sandbox, session.id, key)
    acts = await sandbox.recover_orphans()
    if any(obj.workspace_key == key for obj in await sandbox._list_labelled_objects()):
        raise AssertionError("an object with no row was not destroyed")
    if not any(key in act for act in acts):
        raise AssertionError(f"the walk did not log the destroy of the object with no row: {acts}")


async def check_recovery_removes_a_lapsed_creating_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A ``creating`` row whose claim lapsed is removed."""
    lapsed = SessionRow(
        id=f"sbx-{new_token()}",
        workspace_key="conf-lapsed",
        state="creating",
        durability="ephemeral",
        state_cause=None,
        state_detail=None,
        image=config.image,
        cache_key=None,
        spec_digest="",
        ttl_seconds=300,
        expires_at=None,
        created_at=sandbox._now().isoformat(),
        workspace_path=None,
        home_path=None,
        holder=new_token(),
        create_id="",
        object_descriptor="",
    )
    ledger = sandbox.session_ledger
    await ledger.take_for_create(lapsed, Hold(HoldKind.CREATE, lapsed.holder), timeout_ms=50, may_wake=False)
    await asyncio.sleep(0.2)
    acts = await sandbox.recover_orphans()
    if await ledger.read_row(lapsed.id) is not None:
        raise AssertionError("a creating row whose claim lapsed was not removed")
    if not any("conf-lapsed" in act for act in acts):
        raise AssertionError(f"the walk did not log the removal of the lapsed creating row: {acts}")
