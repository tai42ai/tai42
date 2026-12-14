"""The ledger checks of the sandbox conformance suite: one ledger across workers, the creating claim, the recovery.

A second worker on the ledger's Redis sees every row and acts on every session. A slow create renews
its claim and is never ended under its creator. The recovery leaves alone a ``running`` row whose
compute runs, and what came up since it read the rows; a ``running`` row whose compute was ended
behind the ledger's back (:func:`end_listed_objects`) becomes ``asleep`` with ``state_cause``
``recovered`` and its finding where persistent and is removed where ephemeral; a compute with no row
is ended, its disks kept, and the next create on its key comes up over them; a ``creating`` row
whose claim lapsed is removed, and so is an environment no prepare holds and no row names.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

from tai42_contract.sandbox import (
    ExecResult,
    PreparedEnvironmentRef,
    SandboxFileNotFoundError,
    SandboxSession,
    SandboxSessionNotFoundError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_environment,
    conformance_spec,
    delayed,
    expect_exec_works,
    expect_file_as_put,
    moved_clock,
    overridden_settings,
    peer_of,
    permissive_policy,
    persistent_spec,
    runtime_of,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_key import (
    computes_on,
    drop_key,
    expect_home_file,
    expect_no_compute,
    forget_row,
    write_home_file,
)
from tai42_kit.sandbox.create_checks import resolve_spec
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.provider_seam import ListedEnvironment
from tai42_kit.sandbox.session_create import creating_row

# The timeout of a claim the suite plants and leaves to lapse.
_LAPSING_SECONDS = 0.1

# The claim timeout of the slow-create case, and how much slower than it the create runs.
_SHORT_TIMEOUT_SECONDS = 0.6
_SLOW_SECONDS = 1.5

# The exec in flight across a recovery: it writes its start file, then waits for its go file and ends.
_STARTED_FILE = "conf-in-flight.started"
_GO_FILE = "conf-in-flight.go"
_IN_FLIGHT_ARGV = (
    "sh",
    "-c",
    f": > {_STARTED_FILE}; while [ ! -e {_GO_FILE} ]; do sleep 0.05; done; echo done",
)


async def check_one_ledger_across_workers(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A second worker over the ledger's Redis sees the row, and its handle runs every act and moves the TTL."""
    peer = peer_of(config)
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-durable"))
    try:
        if session.id not in {info.id for info in await peer.list_sessions()}:
            raise AssertionError("a second worker on the ledger did not see the row")
        theirs = await peer.get_session(session.id)
        info = await theirs.info()
        if (info.state, info.workspace_key) != ("running", "conf-durable"):
            raise AssertionError(f"a second worker's handle did not read the row: {info}")
        await expect_exec_works(theirs, "an exec on a second worker's handle")
        interactive = await theirs.exec_start(["cat"], timeout_seconds=30)
        await interactive.kill()
        await theirs.put_file("theirs.txt", b"theirs")
        shared = "two workers' handles of one session did not share its workspace"
        await expect_file_as_put(session, "theirs.txt", b"theirs", shared)
        await session.put_file("ours.txt", b"ours")
        await expect_file_as_put(theirs, "ours.txt", b"ours", shared)
        if info.expires_at is None:
            raise AssertionError("a session with a TTL has no expires_at")
        with moved_clock(peer, info.expires_at):
            await theirs.touch()
        touched = (await session.info()).expires_at
        if touched is None or touched <= info.expires_at:
            raise AssertionError("a second worker's touch did not move the session's expires_at")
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
    """A create slower than its claim's timeout renews the claim, and a recovery meanwhile leaves it alone."""
    peer = peer_of(config)
    with (
        overridden_settings(sandbox, create_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
        overridden_settings(peer, create_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
        wrapped_primitive(sandbox, "_create_compute", delayed(_SLOW_SECONDS)),
    ):
        create = asyncio.create_task(sandbox.create_session(conformance_spec(config, workspace_key="conf-slow")))
        await asyncio.sleep(_SLOW_SECONDS / 2 + _SHORT_TIMEOUT_SECONDS)
        acts = await peer.recover_orphans()
        await asyncio.wait({create})
    if any("conf-slow" in act for act in acts):
        raise AssertionError(f"a recovery acted on a create in flight: {acts}")
    session = create.result()
    try:
        ran = await session.exec(["true"], timeout_seconds=30)
        if ran.exit_code != 0:
            raise AssertionError(f"an exec in a session created slowly failed: {ran}")
    finally:
        await session.destroy()


async def end_listed_objects(sandbox: ManagedSandbox, session_id: str) -> None:
    """End the compute of ``session_id`` behind the ledger's back: its row stays ``running``, its listed objects ended.

    The suite's seam for a compute lost outside the platform: every compute the listing names for
    the row's workspace key is ended.
    """
    row = await sandbox.read_session(session_id)
    for listed in await computes_on(sandbox, row.workspace_key):
        await sandbox._destroy_compute(listed.provider_ref)


async def _wait_until_started(session: KitSandboxSession, in_flight: asyncio.Task[ExecResult]) -> None:
    """Return once the exec ``in_flight`` has written its start file; fail where it ends first or within 30 s."""
    deadline = asyncio.get_running_loop().time() + 30
    while not await _has_file(session, _STARTED_FILE):
        if in_flight.done():
            raise AssertionError(
                f"the exec meant to be in flight across the recovery ended first: {in_flight.result()}"
            )
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the exec meant to be in flight across the recovery did not start within 30 s")
        await asyncio.sleep(0.05)


async def _has_file(session: KitSandboxSession, path: str) -> bool:
    try:
        await session.get_file(path)
    except SandboxFileNotFoundError:
        return False
    return True


async def check_recovery_leaves_a_live_compute_alone(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A ``running`` row whose compute runs is left alone by the recovery, in each durability the provider keeps.

    The listing the recovery reads names the compute with its row and its durability. An exec in flight
    across the recovery completes, the recovery acts on nothing of its key, ``info`` reads ``running`` and a
    second exec succeeds.
    """
    keys = [("conf-live-e", "ephemeral")]
    if config.check_persistent_survives:
        keys.append(("conf-live-p", "persistent"))
    sessions = [
        await sandbox.create_session(conformance_spec(config, workspace_key=key, durability=durability))
        for key, durability in keys
    ]
    in_flight = [asyncio.create_task(session.exec(list(_IN_FLIGHT_ARGV), timeout_seconds=30)) for session in sessions]
    try:
        for session, task in zip(sessions, in_flight, strict=True):
            await _wait_until_started(session, task)
            await _expect_listed(sandbox, session)
        acts = await sandbox.recover_orphans()
        for session, task in zip(sessions, in_flight, strict=True):
            await _expect_left_alone(session, task, acts)
    finally:
        for task in in_flight:
            task.cancel()
        await asyncio.gather(*in_flight, return_exceptions=True)
        for session in sessions:
            await session.destroy()


async def _expect_listed(sandbox: ManagedSandbox, session: KitSandboxSession) -> None:
    """Assert the provider lists one compute on ``session``'s key, with its row and its durability."""
    key = session.workspace_key
    found = [(listed.row_id, listed.durability) for listed in await computes_on(sandbox, key)]
    if found != [(session.id, session.durability)]:
        raise AssertionError(
            f"the compute of the {session.durability} session {session.id} on workspace {key} is listed as {found}"
        )


async def _expect_left_alone(session: KitSandboxSession, in_flight: asyncio.Task[ExecResult], acts: list[str]) -> None:
    """Assert the recovery that made ``acts`` left ``session`` serving: its exec ``in_flight`` ends, another runs."""
    key = session.workspace_key
    if any(key in act for act in acts):
        raise AssertionError(f"the recovery acted on the live session of workspace {key}: {acts}")
    if in_flight.done():
        raise AssertionError(f"the exec in flight on workspace {key} ended across the recovery: {in_flight.result()}")
    await session.put_file(_GO_FILE, b"")
    finished = await in_flight
    if (finished.exit_code, finished.stdout.strip()) != (0, "done"):
        raise AssertionError(f"the exec in flight on workspace {key} did not complete: {finished}")
    if (await session.info()).state != "running":
        raise AssertionError(f"the live session of workspace {key} did not read running after the recovery")
    await expect_exec_works(session, f"an exec after the recovery on workspace {key}")


async def check_recovery_removes_a_lost_ephemeral_session(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An ephemeral ``running`` row whose compute was ended behind the ledger's back is removed."""
    key = "conf-lost-e"
    lost = await sandbox.create_session(conformance_spec(config, workspace_key=key))
    await end_listed_objects(sandbox, lost.id)
    acts = await sandbox.recover_orphans()
    if await sandbox.session_ledger.read_row(lost.id) is not None:
        raise AssertionError("an ephemeral running row with no object was not removed")
    _expect_act_on(key, acts)


async def check_recovery_sleeps_a_lost_persistent_session(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A persistent ``running`` row whose compute was ended behind the ledger's back becomes ``asleep``, and wakes.

    Its ``state_cause`` is ``recovered`` and its ``state_detail`` the finding.
    """
    key = "conf-lost-p"
    spec = persistent_spec(config, key)
    try:
        lost = await sandbox.create_session(spec)
        await lost.put_file("kept.txt", b"kept")
        await end_listed_objects(sandbox, lost.id)
        acts = await sandbox.recover_orphans()
        slept = await (await sandbox.get_session(lost.id)).info()
        if (slept.state, slept.state_cause) != ("asleep", "recovered") or not slept.state_detail:
            raise AssertionError(f"a persistent running row with no object was not recovered asleep: {slept}")
        if slept.id not in {info.id for info in await sandbox.list_sessions() if info.state_cause == "recovered"}:
            raise AssertionError("list_sessions does not carry the recovered row's state_cause")
        _expect_act_on(key, acts)
        woken = await sandbox.create_session(spec)
        if woken.id != lost.id:
            raise AssertionError("the create over a recovered row did not wake it")
        await expect_file_as_put(woken, "kept.txt", b"kept", "a recovered session's disks were not kept")
    finally:
        await drop_key(sandbox, key)


def _expect_act_on(name: str, acts: list[str]) -> None:
    if not any(name in act for act in acts):
        raise AssertionError(f"the recovery did not log its act on {name}: {acts}")


async def check_recovery_destroys_a_compute_with_no_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A compute with no row is destroyed."""
    rowless = await sandbox.create_session(conformance_spec(config, workspace_key="conf-rowless"))
    await _recover_over_a_compute_with_no_row(sandbox, rowless)


async def check_recovery_keeps_the_disks_of_a_compute_with_no_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A persistent session's compute with no row is destroyed, its disks kept for the next session on its key.

    The ledger that lost the row lost the record of the disks too, so the provider is asked to make
    the disks that stand, and leaves them as they are.
    """
    key = "conf-rowless-kept"
    spec = persistent_spec(config, key)
    clause = "the recovery's end of a compute with no row did not keep its disks"
    try:
        rowless = await sandbox.create_session(spec)
        await rowless.put_file("kept.txt", b"kept")
        await write_home_file(await runtime_of(rowless), "kept")
        await _recover_over_a_compute_with_no_row(sandbox, rowless)
        following = await sandbox.create_session(spec)
        await expect_file_as_put(following, "kept.txt", b"kept", clause)
        await expect_home_file(await runtime_of(following), "kept", clause)
    finally:
        await drop_key(sandbox, key)


async def _recover_over_a_compute_with_no_row(sandbox: ManagedSandbox, session: KitSandboxSession) -> None:
    """Drop ``session``'s row, recover, and require its compute destroyed and the act logged."""
    key = session.workspace_key
    await forget_row(sandbox, session.id, key)
    acts = await sandbox.recover_orphans()
    await expect_no_compute(sandbox, key, "the recovery over a compute with no row")
    _expect_act_on(key, acts)


async def check_recovery_removes_a_lapsed_creating_row(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A ``creating`` row whose claim lapsed is removed."""
    key = "conf-lapsed"
    ledger = sandbox.session_ledger
    lapsed = creating_row(sandbox, resolve_spec(conformance_spec(config, workspace_key=key), permissive_policy()))
    await ledger.take_for_create(lapsed, Claim.new(_LAPSING_SECONDS))
    await asyncio.sleep(_LAPSING_SECONDS * 2)
    acts = await sandbox.recover_orphans()
    if await ledger.read_row(lapsed.id) is not None:
        raise AssertionError("a creating row whose claim lapsed was not removed")
    _expect_act_on(key, acts)


async def check_recovery_leaves_what_came_up_since_it_read_the_rows(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A compute whose row another worker wrote after the recovery read the rows, before it listed, is left alone."""
    key = "conf-since"
    peer = peer_of(config)

    async def _create() -> SandboxSession:
        return await peer.create_session(conformance_spec(config, workspace_key=key))

    acts, session = await _recover_with(sandbox, _create)
    try:
        if not await computes_on(sandbox, key) or any(key in act for act in acts):
            raise AssertionError(f"the recovery ended a compute whose row appeared after it read the rows: {acts}")
        ran = await session.exec(["true"], timeout_seconds=30)
        if ran.exit_code != 0:
            raise AssertionError(f"an exec in a session created during a recovery failed: {ran}")
    finally:
        await session.destroy()


async def check_recovery_leaves_an_environment_prepared_since_it_read_the_rows(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An environment another worker prepared after the recovery read the rows, before it listed, is left alone."""
    peer = peer_of(config)
    definition = conformance_environment(config, "since")

    async def _prepare() -> PreparedEnvironmentRef:
        return await peer.prepare_environment(definition)

    acts, ref = await _recover_with(sandbox, _prepare)
    if ref not in await sandbox.list_prepared_environments() or not await _is_listed(sandbox, ref.cache_key):
        raise AssertionError(f"the recovery removed an environment whose row appeared after it read the rows: {acts}")


async def _recover_with[T](sandbox: ManagedSandbox, act: Callable[[], Awaitable[T]]) -> tuple[list[str], T]:
    """Run the recovery with ``act`` run between its read of the rows and its listing; what each returned."""
    done: list[T] = []

    def _after_act(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _list() -> Any:
            if not done:
                done.append(await act())
            return await original()

        return _list

    with wrapped_primitive(sandbox, "_list_objects", _after_act):
        acts = await sandbox.recover_orphans()
    if not done:
        raise AssertionError("the recovery did not list the provider's objects")
    return acts, done[0]


async def check_recovery_removes_an_environment_no_prepare_holds(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An environment with no row, and a ``preparing`` row whose claim lapsed, are each removed."""
    environments = sandbox.environment_ledger
    rowless = (await sandbox.prepare_environment(conformance_environment(config, "rowless"))).cache_key
    async with sandbox._store.client() as redis:
        await cast("Any", redis.delete(environments._row_key(rowless)))
        await cast("Any", redis.srem(environments._rows_key(), rowless))
    lapsed = conformance_environment(config, "stopped").cache_key
    if not await environments.take_free(lapsed, Claim.new(_LAPSING_SECONDS)):
        raise AssertionError("the suite could not plant a stopped preparer's claim")
    await asyncio.sleep(_LAPSING_SECONDS * 2)
    acts = await sandbox.recover_orphans()
    if await _is_listed(sandbox, rowless):
        raise AssertionError("an environment with no row was not removed")
    if lapsed in {row.cache_key for row in await environments.list_rows()}:
        raise AssertionError("a preparing row whose claim lapsed was not removed")
    for cache_key in (rowless, lapsed):
        _expect_act_on(cache_key, acts)


async def _is_listed(sandbox: ManagedSandbox, cache_key: str) -> bool:
    """Whether the provider lists the environment object of ``cache_key``."""
    return any(
        isinstance(listed, ListedEnvironment) and listed.cache_key == cache_key
        for listed in await sandbox._list_objects()
    )
