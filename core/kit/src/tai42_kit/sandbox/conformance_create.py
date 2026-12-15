"""The checks of the sandbox conformance suite on a create that does not reach its running session.

A create that fails or is refused leaves its key as it found it: a new key free, an ``asleep`` row
as it was, kept disks recorded, and no compute. Where the end of its compute fails too, the error
raised carries both and the next recovery ends the compute. A creator that stops in the middle
leaves its claim to lapse; the recovery then removes its row and the next create adopts the disks.
A create whose claim another worker took ends what it made. A create over a compute an earlier
creator left on the key goes on: a leftover its compute's name conflicts with is removed, an end of
it after that reported as no act, and one under another name is left to the recovery. A persistent
compute stands under its key's name, so a persistent create always meets its key's leftover: it
renews its claim first and comes up as its row's one compute on the key. A creator whose own claim
lapsed removes nothing standing on its key.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

from tai42_contract.sandbox import (
    PreparedEnvironmentRef,
    SandboxCreateTakenOverError,
    SandboxEnvironmentNotReadyError,
    SandboxError,
    SandboxRefusedError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.claims import ClaimLostError
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_environment,
    conformance_spec,
    expect_exec_works,
    expect_failure,
    expect_file_as_put,
    expect_refusal,
    followed_by,
    no_claim_to_lose,
    overridden_settings,
    peer_of,
    permissive_policy,
    persistent_spec,
    raising,
    raising_once_done,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_key import (
    KeyState,
    computes_on,
    drop_key,
    expect_key_state,
    expect_no_compute,
    forget_row,
    key_state,
)
from tai42_kit.sandbox.create_checks import resolve_spec
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.provider_seam import ProviderRef
from tai42_kit.sandbox.session_create import creating_row

# The claim timeout of the creator that stops, and how long after its last renewal the claim has lapsed.
_SHORT_TIMEOUT_SECONDS = 0.6
_PAST_THE_TIMEOUT_SECONDS = 1.0

_FREE_KEY = KeyState(row=None, disks_kept=False)


class _CreatorStoppedError(BaseException):
    """The end of a creating worker inside its primitive: no handler of an error or a cancellation runs on it."""


async def check_a_create_whose_primitive_raises(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create whose compute fails leaves no row and no compute, and its key is free at once."""
    key = "conf-raise"
    spec = conformance_spec(config, workspace_key=key)
    failure = SandboxError("the conformance suite failed this compute")
    what = "a create whose primitive raised"
    with wrapped_primitive(sandbox, "_create_compute", raising(failure)):
        await expect_failure(sandbox.create_session(spec), what, failure)
    await expect_key_state(sandbox, key, _FREE_KEY, what)
    await expect_no_compute(sandbox, key, what)
    await (await sandbox.create_session(spec)).destroy()


async def check_a_wake_whose_primitive_raises(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake whose compute fails leaves its row asleep as it was and records no kept disks; the next one wakes it."""
    key = "conf-raise-wake"
    spec = persistent_spec(config, key)
    failure = SandboxError("the conformance suite failed this compute")
    what = "a wake whose primitive raised"
    try:
        slept = await _slept_session(sandbox, spec)
        left = await key_state(sandbox, key)
        with wrapped_primitive(sandbox, "_create_compute", raising(failure)):
            await expect_failure(
                sandbox.create_session(spec.model_copy(update={"labels": {"turn": "failed"}})), what, failure
            )
        await expect_key_state(sandbox, key, left, what)
        await expect_no_compute(sandbox, key, what)
        woken = await sandbox.create_session(spec)
        if woken.id != slept.id:
            raise AssertionError(f"the create after {what} did not wake its row")
        await expect_file_as_put(woken, "kept.txt", b"kept", f"{what} did not keep the session's disks")
    finally:
        await drop_key(sandbox, key)


async def _slept_session(sandbox: ManagedSandbox, spec: SandboxSessionSpec) -> KitSandboxSession:
    """An asleep session of ``spec`` whose workspace holds ``kept.txt``."""
    session = await sandbox.create_session(spec)
    await session.put_file("kept.txt", b"kept")
    await sandbox.sleep_session(session.id)
    return session


async def check_a_create_whose_end_fails_too(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create that fails with its compute up, whose end fails too, raises both and leaves its key as it found it.

    The compute left is ended by the next recovery.
    """
    await _check_an_end_that_fails(sandbox, conformance_spec(config, workspace_key="conf-end-fails"), "a create")


async def check_a_wake_whose_end_fails_too(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake that fails with its compute up, whose end fails too, raises both and leaves its row asleep as it was.

    The compute left, whose row is asleep, is ended by the next recovery.
    """
    key = "conf-end-fails-wake"
    spec = persistent_spec(config, key)
    try:
        await _slept_session(sandbox, spec)
        await _check_an_end_that_fails(sandbox, spec, "a wake")
        woken = await sandbox.create_session(spec)
        await expect_file_as_put(woken, "kept.txt", b"kept", "a wake whose end failed did not keep the disks")
    finally:
        await drop_key(sandbox, key)


async def _check_an_end_that_fails(sandbox: ManagedSandbox, spec: SandboxSessionSpec, create: str) -> None:
    key = str(spec.workspace_key)
    what = f"{create} whose end failed too"
    left = await key_state(sandbox, key)
    failure = SandboxError("the conformance suite failed this create")
    end_failure = SandboxError("the conformance suite failed this end")
    with (
        wrapped_primitive(sandbox, "_materialise_environment", raising(failure)),
        wrapped_primitive(sandbox, "_destroy_compute", raising(end_failure)),
    ):
        raised = await expect_failure(sandbox.create_session(spec), what, failure)
    if not any(str(end_failure) in text for text in (str(raised), *getattr(raised, "__notes__", ()))):
        raise AssertionError(f"{what} did not raise the failure of its end: {raised!r}")
    await expect_key_state(sandbox, key, left, what)
    if not await computes_on(sandbox, key):
        raise AssertionError(f"{what} lists no compute left, so the recovery's end of it proves nothing")
    await sandbox.recover_orphans()
    await expect_no_compute(sandbox, key, f"the recovery after {what}")
    await expect_key_state(sandbox, key, left, f"the recovery after {what}")


async def check_a_wake_whose_creator_stops(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake whose worker stops with its compute coming up is ended by the recovery once its claim lapsed.

    The recovery removes its row and ends its compute, the disks kept and recorded; the next create
    on the key is a session of its own over them.
    """
    key = "conf-stopped"
    spec = persistent_spec(config, key)
    peer = peer_of(config)
    try:
        stopped = await _slept_session(sandbox, spec)
        with (
            overridden_settings(sandbox, create_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
            wrapped_primitive(sandbox, "_create_compute", raising_once_done(_CreatorStoppedError())),
        ):
            try:
                await sandbox.create_session(spec)
            except _CreatorStoppedError:
                pass
            else:
                raise AssertionError("a create whose worker stopped reported done")
        state = await key_state(sandbox, key)
        if state.row is None or state.row.state != "creating" or not state.disks_kept:
            raise AssertionError(f"a wake whose creator stopped did not leave a creating row and its disks: {state}")
        await asyncio.sleep(_PAST_THE_TIMEOUT_SECONDS)
        await peer.recover_orphans()
        what = "the recovery of a wake whose creator stopped"
        await expect_key_state(sandbox, key, KeyState(row=None, disks_kept=True), what)
        await expect_no_compute(sandbox, key, what)
        adopting = await sandbox.create_session(spec)
        if adopting.id == stopped.id:
            raise AssertionError("a create over a stopped wake's disks came up as the row the recovery removed")
        await expect_file_as_put(adopting, "kept.txt", b"kept", f"{what} did not keep the disks")
        await expect_key_state(
            sandbox,
            key,
            KeyState(row=(await key_state(sandbox, key)).row, disks_kept=False),
            "a create that adopted the kept disks",
        )
    finally:
        await drop_key(sandbox, key)


async def check_a_create_on_an_environment_not_ready(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create naming an environment no row names is refused and leaves no row and no compute.

    A provider that prepares no environment refuses the spec.
    """
    key = "conf-env-missing"
    await _expect_environment_refused(sandbox, config, conformance_spec(config, workspace_key=key), "a create")


async def check_a_wake_on_an_environment_not_ready(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A wake naming an environment no row names is refused and leaves its row asleep as it was."""
    key = "conf-env-missing-wake"
    spec = persistent_spec(config, key)
    try:
        await _slept_session(sandbox, spec)
        await _expect_environment_refused(sandbox, config, spec, "a wake")
    finally:
        await drop_key(sandbox, key)


async def _expect_environment_refused(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig, spec: SandboxSessionSpec, create: str
) -> None:
    environment = conformance_environment(config, "never-prepared")
    ref = PreparedEnvironmentRef(cache_key=environment.cache_key, ref="conf-never-prepared")
    refusal: type[SandboxRefusedError] = SandboxEnvironmentNotReadyError
    text = f"prepared environment {environment.cache_key} is not ready"
    if config.supports.environment is None:
        refusal = SandboxSpecRejectedError
        text = "provider cannot honor prepared_environment: it prepares no environment"
    key = str(spec.workspace_key)
    what = f"{create} on an environment that is not ready"
    left = await key_state(sandbox, key)
    on_it = spec.model_copy(update={"image": None, "prepared_environment": ref})
    await expect_refusal(sandbox.create_session(on_it), what, text, refusal=refusal)
    await expect_key_state(sandbox, key, left, what)
    await expect_no_compute(sandbox, key, what)


async def check_a_create_taken_over(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create whose claim another worker took fails with the contract's text, ends its compute, leaves the row."""
    key = "conf-taken-over"
    sessions = sandbox.session_ledger

    async def _lose_the_claim() -> None:
        row = await sessions.read_workspace_row(key)
        if row is None:
            raise AssertionError("a create in flight holds no row")
        async with sandbox._store.client() as redis:
            await cast("Any", redis.hset(sessions._row_key(row.id), "claim", "conf-another-worker"))

    what = "a create another worker took over"
    with wrapped_primitive(sandbox, "_materialise_environment", followed_by(_lose_the_claim)):
        try:
            made = await sandbox.create_session(conformance_spec(config, workspace_key=key))
        except SandboxCreateTakenOverError as failed:
            if str(failed) != f"the create of workspace {key} was taken over by another worker":
                raise AssertionError(f"the failure of {what} does not carry the contract's text: {failed}") from failed
        else:
            await made.destroy()
            raise AssertionError(f"{what} reported done")
    row = (await key_state(sandbox, key)).row
    if row is None or (row.state, row.claim) != ("creating", "conf-another-worker"):
        raise AssertionError(f"{what} wrote the other worker's row: {row}")
    await forget_row(sandbox, row.id, key)
    await expect_no_compute(sandbox, key, what)


async def check_a_create_over_a_leftover_compute(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A create over a compute left on the key with no row goes on, its row's one compute on the key serving.

    A leftover its compute's name conflicts with is removed, its end then reported as no act; one
    under another name stands beside the session, the recovery's to end.
    """
    key = "conf-leftover"
    spec = conformance_spec(config, workspace_key=key)
    resolved = resolve_spec(spec, permissive_policy())
    leftover_row = creating_row(sandbox, resolved)
    leftover = await sandbox._create_compute(leftover_row, resolved, (), no_claim_to_lose)
    try:
        session = await sandbox.create_session(spec)
        try:
            standing = [listed.row_id for listed in await computes_on(sandbox, key)]
            if [row_id for row_id in standing if row_id != leftover_row.id] != [session.id]:
                raise AssertionError(f"a create over a leftover compute left other computes on its key: {standing}")
            await expect_exec_works(session, "an exec after a create over a leftover compute")
            if leftover_row.id not in standing and await sandbox._destroy_compute(leftover):
                raise AssertionError("the end of a compute that no longer stood was answered as made by the call")
        finally:
            await session.destroy()
    finally:
        await sandbox._destroy_compute(leftover)


async def check_a_create_over_a_leftover_under_the_key_s_name(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A persistent create over a compute left under its key's name renews its claim before it meets it, then goes on.

    A persistent compute stands under its key's name, so the create meets the leftover as a conflict
    on its name: a creator whose claim lapsed stops at its renewal's error, the leftover standing, and
    one holding its claim comes up as its row's one compute on the key.
    """
    key = "conf-leftover-key-name"
    spec = persistent_spec(config, key)
    resolved = resolve_spec(spec, permissive_policy())
    await sandbox._ensure_disks(key, resolved)
    leftover_row = creating_row(sandbox, resolved)
    leftover = await sandbox._create_compute(leftover_row, resolved, (), no_claim_to_lose)
    what = "a create over a leftover under the key's name"
    try:
        await _expect_a_lapsed_creator_stopped(sandbox, resolved, leftover_row, meets_its_name=True)
        session = await sandbox.create_session(spec)
        standing = [listed.row_id for listed in await computes_on(sandbox, key)]
        if standing != [session.id]:
            raise AssertionError(f"{what} did not leave its row's one compute on its key: {standing}")
        await expect_exec_works(session, f"an exec after {what}")
    finally:
        await sandbox._destroy_compute(leftover)
        await drop_key(sandbox, key)


async def check_a_creator_whose_claim_lapsed_removes_nothing(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A creator whose own claim lapsed stops at a compute standing on its key, before removing it.

    Every call of its renewal raises, and the primitive raises that error as it is: a primitive that
    called its renewal and returned did not stop. A primitive that returns without calling its
    renewal is one whose key's name meets no conflict: the creator's own compute comes up beside the
    one standing.
    """
    key = "conf-lapsed-creator"
    resolved = resolve_spec(conformance_spec(config, workspace_key=key), permissive_policy())
    holder = creating_row(sandbox, resolved)
    standing = await sandbox._create_compute(holder, resolved, (), no_claim_to_lose)
    try:
        await _expect_a_lapsed_creator_stopped(sandbox, resolved, holder, meets_its_name=False)
    finally:
        await sandbox._destroy_compute(standing)


async def _expect_a_lapsed_creator_stopped(
    sandbox: ManagedSandbox, resolved: SandboxSessionSpec, holder: SessionRow, *, meets_its_name: bool
) -> None:
    """Run a create of ``resolved`` whose every renewal raises over the compute of ``holder``, and judge it.

    It must raise its renewal's error as it is and leave the compute of ``holder`` standing. A create
    that returns is ended; it passes only where it called no renewal and its name may meet no
    conflict (``meets_its_name`` false).
    """
    lost = ClaimLostError("the claim of a conformance create was lost at its renewal")
    renewals = 0

    async def _lapsed() -> None:
        nonlocal renewals
        renewals += 1
        raise lost

    what = "a creator whose claim lapsed over a compute standing on its key"
    made: ProviderRef | None = None
    try:
        made = await sandbox._create_compute(creating_row(sandbox, resolved), resolved, (), _lapsed)
    except Exception as stopped:
        if stopped is not lost:
            raise AssertionError(f"{what} did not raise its renewal's error: {stopped!r}") from stopped
    if made is not None:
        await sandbox._destroy_compute(made)
    on_the_key = [listed.row_id for listed in await computes_on(sandbox, holder.workspace_key)]
    if holder.id not in on_the_key:
        raise AssertionError(f"{what} removed the compute standing there: {on_the_key}")
    if made is not None and renewals:
        raise AssertionError(f"{what} went on past its renewal's error and made a compute")
    if made is not None and meets_its_name:
        raise AssertionError(f"{what}, under the key's name, made a compute without renewing its claim")
