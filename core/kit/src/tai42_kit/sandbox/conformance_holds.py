"""The checks of the sandbox conformance suite on a key another act holds: the refusals, the races and the failed acts.

A create over a ``running`` or a ``creating`` key is refused, on any worker and whatever its durability,
and an ephemeral create never comes up on a key with durable disks, asleep or kept. A session still
being created is neither slept nor destroyed. Creates racing on one key, new or ``asleep``, make one
session, and an ``asleep`` row wakes on any worker. A touch that races an act never brings the row
it ended back. A session slept or reaped while another worker recovers is not recovered as lost
while its end runs within ``create_timeout_seconds``, though another worker's end of it failed
meanwhile, and a destroy that removed the disks leaves none recorded kept, though another destroy
removed the row keeping them. An act whose primitive raises leaves the row and the record of the
disks as they were, and can be run again.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

from tai42_contract.sandbox import (
    SandboxDurabilityChangeError,
    SandboxError,
    SandboxSession,
    SandboxSessionBeingCreatedError,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    delayed,
    expect_exec_works,
    expect_failure,
    expect_refusal,
    followed_by,
    moved_clock,
    peer_of,
    persistent_spec,
    raising,
    recovered_beside,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_key import computes_on, drop_key, expect_key_state, expect_no_compute, key_state

# How long a case waits for a create it holds inside its primitive.
_HELD_CREATE_TIMEOUT_SECONDS = 30.0


async def _expect_held(sandbox: ManagedSandbox, spec: SandboxSessionSpec, what: str) -> None:
    await expect_refusal(
        sandbox.create_session(spec),
        what,
        f"a session is up on workspace {spec.workspace_key}",
        refusal=SandboxWorkspaceHeldError,
    )


async def check_create_over_a_running_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create over a ``running`` key is refused on its creator's worker and on another, and the session serves on."""
    key = "conf-held"
    spec = conformance_spec(config, workspace_key=key)
    session = await sandbox.create_session(spec)
    try:
        await _expect_held(sandbox, spec, "a create over a running key")
        await _expect_held(peer_of(config), spec, "a create over a running key on another worker")
        await expect_exec_works(session, "an exec after a refused create on the session's key")
    finally:
        await session.destroy()


async def check_a_key_of_the_other_durability(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create of the other durability over a ``running`` key is refused, either way round."""
    for durability, other in (("persistent", "ephemeral"), ("ephemeral", "persistent")):
        key = f"conf-held-{durability}"
        session = await sandbox.create_session(conformance_spec(config, workspace_key=key, durability=durability))
        try:
            spec = conformance_spec(config, workspace_key=key, durability=other)
            await _expect_held(sandbox, spec, f"a create of an {other} session over a running {durability} key")
        finally:
            await session.destroy()


async def check_acts_on_a_key_being_created(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """While a create is under way, another on its key is refused and so are its session's sleep and destroy."""
    key = "conf-creating"
    spec = persistent_spec(config, key)
    peer = peer_of(config)
    try:
        async with _create_held_in_its_primitive(sandbox, spec) as session_id:
            await _expect_held(peer, spec, "a create over a key being created")
            text = f"a session is being created on workspace {key}"
            for verb, act in (("sleep", peer.sleep_session), ("destroy", peer.destroy_session)):
                what = f"a {verb} of a session being created"
                await expect_refusal(act(session_id), what, text, refusal=SandboxSessionBeingCreatedError)
        session = await sandbox.get_session(session_id)
        if (await session.info()).state != "running":
            raise AssertionError("a create refused acts met while it was under way did not reach its running session")
    finally:
        await drop_key(sandbox, key)


@contextlib.asynccontextmanager
async def _create_held_in_its_primitive(sandbox: ManagedSandbox, spec: SandboxSessionSpec) -> AsyncIterator[str]:
    """A create of ``spec`` that waits inside its primitive for the block, and ends after it: the id of its row."""
    entered: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    go_on = asyncio.Event()

    def _wait_inside(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def _wait(row: Any, *args: Any) -> Any:
            entered.set_result(row.id)
            await go_on.wait()
            return await original(row, *args)

        return _wait

    with wrapped_primitive(sandbox, "_create_compute", _wait_inside):
        create = asyncio.create_task(sandbox.create_session(spec))
        try:
            await asyncio.wait({create, entered}, return_when=asyncio.FIRST_COMPLETED)
            if not entered.done():
                await create
                raise AssertionError("a create reported done with no compute created")
            yield entered.result()
        finally:
            go_on.set()
            await asyncio.wait_for(create, timeout=_HELD_CREATE_TIMEOUT_SECONDS)


async def check_an_ephemeral_create_over_durable_disks(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An ephemeral create over an ``asleep`` session's key, or over the disks an ended one left, is refused."""
    key = "conf-durable-disks"
    ephemeral = conformance_spec(config, workspace_key=key)
    text = f"workspace {key} has durable disks: a wake cannot change durability"
    try:
        session = await sandbox.create_session(persistent_spec(config, key))
        await sandbox.sleep_session(session.id)
        for what in ("an ephemeral create over an asleep session", "an ephemeral create over kept disks"):
            left = await key_state(sandbox, key)
            await expect_refusal(sandbox.create_session(ephemeral), what, text, refusal=SandboxDurabilityChangeError)
            await expect_key_state(sandbox, key, left, what)
            await expect_no_compute(sandbox, key, what)
            await session.destroy(remove_workspace=False)
    finally:
        await drop_key(sandbox, key)


async def check_two_creates_on_one_new_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Two creates on one new key at once, each on a worker of its own, make one session."""
    key = "conf-race"
    session = await _race_two_creates(sandbox, config, conformance_spec(config, workspace_key=key), "new")
    await session.destroy()


async def check_two_wakes_of_one_asleep_row(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Two wakes of one ``asleep`` row at once, each on a worker of its own, make one compute, the row's."""
    key = "conf-race-wake"
    spec = persistent_spec(config, key)
    try:
        slept = await sandbox.create_session(spec)
        await sandbox.sleep_session(slept.id)
        woken = await _race_two_creates(sandbox, config, spec, "asleep")
        if woken.id != slept.id:
            raise AssertionError("a wake did not bring back the asleep row")
    finally:
        await drop_key(sandbox, key)


async def _race_two_creates(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig, spec: SandboxSessionSpec, found: str
) -> SandboxSession:
    """Create ``spec`` on two workers at once over its ``found`` key: one session, one refusal, one compute."""
    key = str(spec.workspace_key)
    results = await asyncio.gather(
        sandbox.create_session(spec), peer_of(config).create_session(spec), return_exceptions=True
    )
    sessions = [result for result in results if isinstance(result, SandboxSession)]
    refused = [result for result in results if isinstance(result, SandboxWorkspaceHeldError)]
    if (len(sessions), len(refused)) != (1, 1):
        raise AssertionError(f"two creates on one {found} key did not make one session and one refusal: {results}")
    rows = [info.id for info in await sandbox.list_sessions() if info.workspace_key == key]
    computes = [listed.row_id for listed in await computes_on(sandbox, key)]
    if rows != [sessions[0].id] or computes != rows:
        raise AssertionError(
            f"two creates on one {found} key did not leave one row and its one compute: {rows}, {computes}"
        )
    return sessions[0]


async def check_a_slept_row_woken_on_another_worker(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A session slept and woken on another worker is the same row, which its creator's handle runs on."""
    key = "conf-wake-peer"
    spec = persistent_spec(config, key)
    peer = peer_of(config)
    try:
        created = await sandbox.create_session(spec)
        await peer.sleep_session(created.id)
        woken = await peer.create_session(spec)
        if woken.id != created.id:
            raise AssertionError("a wake on another worker did not take the slept row")
        info = await created.info()
        if (info.state, info.state_cause) != ("running", None):
            raise AssertionError(f"a row woken on another worker does not read running: {info}")
        for session in (woken, created):
            await expect_exec_works(session, "an exec in a session woken on another worker")
    finally:
        await drop_key(sandbox, key)


async def _expect_gone(touch: Awaitable[None], session_id: str) -> None:
    await expect_refusal(
        touch,
        "a touch on a gone session",
        f"sandbox session {session_id!r} not found",
        refusal=SandboxSessionNotFoundError,
    )


async def check_touch_against_a_reap(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A touch before the reap keeps the session; a touch after it finds the ephemeral session gone."""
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
        await _expect_gone(session.touch(), session.id)


async def check_touch_against_a_destroy(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A touch racing a destroy is done before it or finds the session gone, and never writes the row again."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-touch-destroy"))
    touched, destroyed = await asyncio.gather(
        session.touch(), sandbox.destroy_session(session.id), return_exceptions=True
    )
    if destroyed is not None:
        raise AssertionError(f"a destroy racing a touch failed: {destroyed!r}")
    if touched is not None and not isinstance(touched, SandboxSessionNotFoundError):
        raise AssertionError(f"a touch racing a destroy raised what is not the gone-session refusal: {touched!r}")
    await _expect_gone(session.touch(), session.id)
    if await sandbox.session_ledger.read_row(session.id) is not None:
        raise AssertionError("a touch racing a destroy wrote the row again")


async def check_touch_against_a_sleep(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A touch racing a sleep, or after it, is done and leaves the session ``asleep``."""
    key = "conf-touch-sleep"
    try:
        session = await sandbox.create_session(persistent_spec(config, key))
        await asyncio.gather(session.touch(), sandbox.sleep_session(session.id))
        slept = await session.info()
        if slept.expires_at is None:
            raise AssertionError("an asleep session with a TTL has no expires_at")
        with moved_clock(sandbox, slept.expires_at):
            await session.touch()
        touched = await session.info()
        if (slept.state, touched.state) != ("asleep", "asleep"):
            raise AssertionError(f"a touch of a slept session did not leave it asleep: {touched}")
        if touched.expires_at is None or touched.expires_at <= slept.expires_at:
            raise AssertionError("a touch of a slept session did not extend its expires_at")
    finally:
        await drop_key(sandbox, key)


async def check_a_sleep_and_a_recovery_on_one_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A session slept while another worker recovers reads slept by the platform, and the recovery acts on nothing."""
    key = "conf-sleep-recovery"
    try:
        session = await sandbox.create_session(persistent_spec(config, key))
        acts = await recovered_beside(sandbox, peer_of(config), lambda: sandbox.sleep_session(session.id))
        info = await session.info()
        if (info.state, info.state_cause, info.state_detail) != ("asleep", "sleep", None):
            raise AssertionError(f"a session slept during a recovery does not read as slept: {info}")
        if any(key in act for act in acts):
            raise AssertionError(f"a recovery acted on a session being slept: {acts}")
    finally:
        await drop_key(sandbox, key)


async def check_a_reap_and_a_recovery_on_one_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A reap that ends an ephemeral session while another worker recovers names it, and the recovery does not."""
    key = "conf-reap-recovery"
    session = await sandbox.create_session(conformance_spec(config, workspace_key=key))
    expires_at = (await session.info()).expires_at
    if expires_at is None:
        raise AssertionError("a session with a TTL has no expires_at")
    reaped: list[str] = []

    async def _reap() -> None:
        reaped.extend(await sandbox.reap())

    with moved_clock(sandbox, expires_at):
        acts = await recovered_beside(sandbox, peer_of(config), _reap)
    if session.id not in reaped:
        raise AssertionError(f"a reap during a recovery did not name the session it ended: {reaped}")
    if any(key in act for act in acts):
        raise AssertionError(f"a recovery acted on a session being reaped: {acts}")


async def check_a_sleep_and_a_recovery_beside_a_destroy_that_fails(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A session slept beside another worker's failing destroy reads slept, and a recovery meanwhile acts on nothing."""
    key = "conf-sleep-failed-destroy"
    later, peer = peer_of(config), peer_of(config)
    acts: list[str] = []
    try:
        session = await sandbox.create_session(persistent_spec(config, key))

        async def _failed_destroy_then_recovery() -> None:
            failure = SandboxError("the conformance suite made this primitive raise")
            with wrapped_primitive(later, "_destroy_compute", raising(failure)):
                await expect_failure(
                    later.destroy_session(session.id, remove_workspace=False),
                    "a destroy whose primitive raised",
                    failure,
                )
            acts.extend(await peer.recover_orphans())

        with wrapped_primitive(sandbox, "_destroy_compute", followed_by(_failed_destroy_then_recovery)):
            await sandbox.sleep_session(session.id)
        info = await session.info()
        if (info.state, info.state_cause, info.state_detail) != ("asleep", "sleep", None):
            raise AssertionError(
                f"a session slept beside a failed destroy and a recovery does not read as slept: {info}"
            )
        if any(key in act for act in acts):
            raise AssertionError(f"a recovery acted on a session being slept beside a failed destroy: {acts}")
    finally:
        await drop_key(sandbox, key)


async def check_a_destroy_overtaken_by_one_that_keeps_the_disks(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A destroy that removed the disks leaves none recorded kept, though another removed the row keeping them."""
    key = "conf-destroy-twice"
    spec = persistent_spec(config, key)
    peer = peer_of(config)
    try:
        session = await sandbox.create_session(spec)
        keep = followed_by(lambda: peer.destroy_session(session.id, remove_workspace=False))
        with wrapped_primitive(sandbox, "_remove_disks", keep):
            await session.destroy()
        left = await key_state(sandbox, key)
        if left.row is not None or left.disks_kept:
            raise AssertionError(f"a destroy overtaken by one that keeps the disks left workspace {key} as {left}")
        await sandbox.create_session(spec)
    finally:
        await drop_key(sandbox, key)


async def check_a_destroy_whose_primitive_raises(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A destroy whose end of the compute raises leaves the session running, and the next one ends it."""
    key = "conf-fail-destroy"
    session = await sandbox.create_session(conformance_spec(config, workspace_key=key))
    await _check_an_act_that_fails(
        sandbox, key, "_destroy_compute", lambda: sandbox.destroy_session(session.id), "a destroy"
    )
    await expect_no_compute(sandbox, key, "a destroy")


async def check_a_sleep_whose_primitive_raises(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A sleep whose end of the compute raises leaves the session running, its exec with it; the next one sleeps it."""
    key = "conf-fail-sleep"
    try:
        session = await sandbox.create_session(persistent_spec(config, key))
        interactive = await session.exec_start(["cat"], timeout_seconds=60)

        async def _sleep() -> None:
            await sandbox.sleep_session(session.id)

        async def _still_serves() -> None:
            await interactive.write_stdin(b"alive\n")
            await expect_exec_works(session, "an exec after a sleep whose primitive raised")

        await _check_an_act_that_fails(sandbox, key, "_destroy_compute", _sleep, "a sleep", between=_still_serves)
        if (await session.info()).state != "asleep":
            raise AssertionError("the sleep after a sleep whose primitive raised did not sleep the session")
        await expect_no_compute(sandbox, key, "a sleep")
    finally:
        await drop_key(sandbox, key)


async def check_a_remove_workspace_whose_primitive_raises(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A ``remove_workspace`` whose removal raises leaves the disks recorded kept, and the next one removes them."""
    key = "conf-fail-remove"
    try:
        session = await sandbox.create_session(persistent_spec(config, key))
        await session.destroy(remove_workspace=False)
        await _check_an_act_that_fails(
            sandbox, key, "_remove_disks", lambda: sandbox.remove_workspace(key), "a remove_workspace"
        )
        if (await key_state(sandbox, key)).disks_kept:
            raise AssertionError("the remove_workspace after one whose primitive raised left the disks recorded kept")
    finally:
        await drop_key(sandbox, key)


async def _check_an_act_that_fails(
    sandbox: ManagedSandbox,
    key: str,
    primitive: str,
    act: Callable[[], Awaitable[None]],
    what: str,
    *,
    between: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Run ``act``, which is ``what``, with ``primitive`` raising, then as it is: the ledger as it was in between."""
    failure = SandboxError("the conformance suite made this primitive raise")
    failed = f"{what} whose primitive raised"
    left = await key_state(sandbox, key)
    with wrapped_primitive(sandbox, primitive, raising(failure)):
        await expect_failure(act(), failed, failure)
    await expect_key_state(sandbox, key, left, failed)
    if between is not None:
        await between()
    await act()


async def check_a_recovery_and_a_create_on_one_key(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A recovery on another worker while a create is under way leaves the create's compute standing."""
    key = "conf-recovery"
    peer = peer_of(config)
    with wrapped_primitive(sandbox, "_create_compute", delayed(0.3)):
        create = asyncio.create_task(sandbox.create_session(conformance_spec(config, workspace_key=key)))
        acts: list[str] = []
        while not create.done():
            acts += await peer.recover_orphans()
            await asyncio.sleep(0.05)
    if any(key in act for act in acts):
        raise AssertionError(f"a recovery acted on a create in flight: {acts}")
    session = create.result()
    try:
        if not await computes_on(sandbox, key):
            raise AssertionError("a recovery ended the compute of a create in flight")
        await expect_exec_works(session, "an exec in a session created during a recovery")
    finally:
        await session.destroy()
