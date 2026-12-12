"""The prepared environments: prepared once under its claim, a hit moving ``last_used_at``, the retention."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxActsFailedError,
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import ManagedSandbox
from tai42_kit.sandbox.claims import ClaimLostError, Hold, HoldKind
from tai42_kit.sandbox.conformance_harness import (
    delayed,
    overridden_settings,
    raising,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.ledger import LedgerStore, SessionLedger
from tai42_kit.sandbox.prepared import PreparedEnvironments
from tai42_kit.sandbox.settings import sandbox_settings
from tai42_kit.time_testing import wait_reached

from .fakes import FakeSandbox
from .slowed_call import slowed_call


def _env(tag: str) -> PreparedEnvironment:
    return PreparedEnvironment(image=f"img:{tag}", home_path="/home/user")


async def test_a_second_prepare_of_one_definition_is_a_hit_with_no_work() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    first = await sandbox.prepare_environment(_env("a"))
    assert await sandbox.prepare_environment(_env("a")) == first
    assert sandbox.prepare_calls == 1
    assert await sandbox.list_prepared_environments() == [first]


async def test_a_prepare_that_raises_after_its_claim_removes_its_row_and_raises_its_error() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    failure = SandboxError("build failed")
    with wrapped_primitive(sandbox, "_prepare_environment", raising(failure)), pytest.raises(SandboxError) as raised:
        await sandbox.prepare_environment(_env("b"))
    assert raised.value is failure
    assert await sandbox.list_prepared_environments() == []
    assert (await sandbox.prepare_environment(_env("b"))).cache_key == _env("b").cache_key


async def test_the_hold_of_a_prepare_reads_as_its_claim_while_it_runs_and_as_none_once_it_raised() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    prepared = sandbox.prepared_environments
    environment = _env("read-hold")
    seen: list[Hold | None] = []

    def reading_then_raising(_original: Callable[..., Awaitable[object]]) -> Callable[..., Awaitable[object]]:
        async def _prepare(_environment: PreparedEnvironment) -> object:
            seen.append(await prepared.read_hold(environment.cache_key))
            raise SandboxError("build failed")

        return _prepare

    with wrapped_primitive(sandbox, "_prepare_environment", reading_then_raising), pytest.raises(SandboxError):
        await sandbox.prepare_environment(environment)

    [held] = seen
    assert held is not None
    assert held.kind is HoldKind.PREPARE
    assert await prepared.read_hold(environment.cache_key) is None


async def test_a_read_of_a_prepare_s_hold_raises_the_error_of_its_redis() -> None:
    failure = ConnectionError("redis is down")

    class _FailingClient:
        async def __aenter__(self) -> object:
            raise failure

        async def __aexit__(self, *_exc: object) -> None:
            return None

    store = LedgerStore(settings=sandbox_settings, client=_FailingClient)  # pyright: ignore[reportArgumentType]
    prepared = PreparedEnvironments(store, SessionLedger(store), now=FakeSandbox()._now)
    with pytest.raises(ConnectionError) as raised:
        await prepared.read_hold(_env("down").cache_key)
    assert raised.value is failure


async def test_the_retention_removes_an_unused_environment_and_keeps_one_a_row_names() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    named = await sandbox.prepare_environment(_env("named"))
    unused = await sandbox.prepare_environment(_env("unused"))
    session = await sandbox.create_session(
        SandboxSessionSpec(prepared_environment=named, workspace_key="w", durability="persistent", ttl_seconds=60)
    )
    await sandbox.sleep_session(session.id)
    retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
    sandbox.clock += timedelta(seconds=retention * 2)

    assert await sandbox.remove_expired_prepared_environments() == [unused.cache_key]
    assert await sandbox.list_prepared_environments() == [named]
    assert unused.cache_key not in sandbox.prepared


async def test_a_retention_whose_first_removal_raises_removes_every_other_expired_environment_then_raises() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    for tag in ("a", "b", "c"):
        await sandbox.prepare_environment(_env(tag))
    failing, *others = await sandbox.list_prepared_environments()
    failure = SandboxError("removal failed")

    def remove(original: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def _remove(ref: PreparedEnvironmentRef) -> None:
            if ref.cache_key == failing.cache_key:
                raise failure
            await original(ref)

        return _remove

    retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
    sandbox.clock += timedelta(seconds=retention * 2)
    with (
        wrapped_primitive(sandbox, "_remove_prepared_environment", remove),
        pytest.raises(SandboxActsFailedError) as raised,
    ):
        await sandbox.remove_expired_prepared_environments()

    assert raised.value.exceptions == (failure,)
    assert failure.__notes__ == [f"the act that failed: the retention's removal of {failing.cache_key}"]
    assert raised.value.__notes__ == [f"made: {ref.cache_key}" for ref in others]
    assert await sandbox.list_prepared_environments() == [failing]


async def test_a_create_naming_a_prepared_environment_moves_its_last_used_at() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    ref = await sandbox.prepare_environment(_env("used"))
    retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
    sandbox.clock += timedelta(seconds=retention - 1)
    session = await sandbox.create_session(
        SandboxSessionSpec(prepared_environment=ref, workspace_key="u", durability="ephemeral", ttl_seconds=60)
    )
    await session.destroy()
    sandbox.clock += timedelta(seconds=retention - 1)

    assert await sandbox.remove_expired_prepared_environments() == []


async def test_the_retention_s_claim_is_renewed_while_a_slow_removal_runs() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    slow = await sandbox.prepare_environment(_env("slow"))
    retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
    sandbox.clock += timedelta(seconds=retention * 2)

    with (
        overridden_settings(sandbox, create_timeout_seconds=0.15),
        wrapped_primitive(sandbox, "_remove_prepared_environment", delayed(0.5)),
    ):
        assert await sandbox.remove_expired_prepared_environments() == [slow.cache_key]
    assert await sandbox.list_prepared_environments() == []


async def test_a_prepare_cancelled_during_its_ready_write_leaves_the_environment_ready() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    prepared = sandbox.prepared_environments
    with pytest.MonkeyPatch.context() as patch:
        releasing = slowed_call(patch, prepared, "_release")
        preparing = asyncio.create_task(sandbox.prepare_environment(_env("cut")))
        await wait_reached(releasing, "the prepare's release")
        preparing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preparing

    [ready] = await sandbox.list_prepared_environments()
    assert ready.cache_key == _env("cut").cache_key
    assert ready.cache_key in sandbox.prepared


def _ready_write_that_lost_its_claim(sandbox: FakeSandbox, patch: pytest.MonkeyPatch) -> asyncio.Event:
    """Make the ready write of ``sandbox``'s prepares find its claim gone; the event is set as one starts."""
    prepared = sandbox.prepared_environments
    original_release = prepared._release
    releasing = asyncio.Event()

    async def lost_release(cache_key: str, *args: object, mode: str, **kwargs: object) -> bool:
        if mode == "ready":
            releasing.set()
            await asyncio.sleep(0.05)
            async with prepared._store.client() as redis:
                await redis.delete(prepared._hold_key(cache_key))
        return await original_release(cache_key, *args, mode=mode, **kwargs)  # pyright: ignore[reportArgumentType]

    patch.setattr(prepared, "_release", lost_release)
    return releasing


async def test_a_prepare_whose_ready_write_lost_its_claim_removes_what_it_made_and_raises() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.MonkeyPatch.context() as patch:
        _ready_write_that_lost_its_claim(sandbox, patch)
        with pytest.raises(ClaimLostError, match=r"the hold of the prepare of .* was lost before its release"):
            await sandbox.prepare_environment(_env("lost"))

    assert sandbox.prepared == {}
    assert await sandbox.list_prepared_environments() == []


async def test_a_prepare_whose_ready_write_lost_its_claim_and_whose_removal_raises_names_the_removal_s_error() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with (
        pytest.MonkeyPatch.context() as patch,
        wrapped_primitive(sandbox, "_remove_prepared_environment", raising(SandboxError("removal failed"))),
    ):
        _ready_write_that_lost_its_claim(sandbox, patch)
        with pytest.raises(
            ClaimLostError, match=r"the hold of the prepare of .* was lost before its release"
        ) as raised:
            await sandbox.prepare_environment(_env("lost-unremovable"))

    cache_key = _env("lost-unremovable").cache_key
    assert str(raised.value).endswith("; the discard of its result failed: SandboxError('removal failed')")
    assert cache_key in sandbox.prepared
    assert await sandbox.list_prepared_environments() == []


async def test_a_prepare_cancelled_during_a_ready_write_that_lost_its_claim_removes_what_it_made() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.MonkeyPatch.context() as patch:
        releasing = _ready_write_that_lost_its_claim(sandbox, patch)
        preparing = asyncio.create_task(sandbox.prepare_environment(_env("lost-cut")))
        await wait_reached(releasing, "the prepare's release")
        preparing.cancel()
        with pytest.raises(asyncio.CancelledError) as raised:
            await preparing

    assert sandbox.prepared == {}
    assert await sandbox.list_prepared_environments() == []
    [note] = raised.value.__notes__
    assert "ClaimLostError" in note
    assert "was lost before its release" in note


async def test_a_create_naming_an_environment_never_prepared_is_refused() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    unprepared = PreparedEnvironmentRef(cache_key=_env("never").cache_key, ref="fake-env-never")

    with pytest.raises(SandboxSpecRejectedError, match=f"prepared_environment {unprepared.cache_key} is not prepared"):
        await sandbox.create_session(
            SandboxSessionSpec(
                prepared_environment=unprepared, workspace_key="w", durability="ephemeral", ttl_seconds=60
            )
        )
    assert sandbox.created_specs == []


class _MiskeyingSandbox(FakeSandbox):
    """A provider that prepares a definition under another definition's key."""

    async def _prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        return await super()._prepare_environment(_env("other"))


async def test_an_environment_prepared_under_another_key_is_removed_and_the_prepare_raises() -> None:
    sandbox = with_permissive_policy(_MiskeyingSandbox())

    with pytest.raises(
        SandboxError, match=f"the provider prepared {_env('other').cache_key} for the definition {_env('a').cache_key}"
    ):
        await sandbox.prepare_environment(_env("a"))
    assert sandbox.prepared == {}
    assert await sandbox.list_prepared_environments() == []


class _RemovalLackingSandbox(FakeSandbox):
    """A provider that prepares environments and lacks their removal."""

    _remove_prepared_environment = ManagedSandbox._remove_prepared_environment


async def test_the_retention_on_a_provider_lacking_the_removal_is_refused_and_keeps_the_environment() -> None:
    sandbox = with_permissive_policy(_RemovalLackingSandbox())
    kept = await sandbox.prepare_environment(_env("a"))
    retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
    sandbox.clock += timedelta(seconds=retention * 2)

    with pytest.raises(SandboxActsFailedError) as raised:
        await sandbox.remove_expired_prepared_environments()
    assert [str(error) for error in raised.value.exceptions] == [
        "the removal of a prepared environment: not supported by _RemovalLackingSandbox"
    ]
    assert await sandbox.list_prepared_environments() == [kept]
