"""The prepared-environment check has teeth: it FAILS loudly against a sandbox that breaks exactly
the prepared-environment property it certifies.

These drive :func:`check_prepared_environment` against deliberately non-conformant fakes: one
whose prepare's hit keeps ``last_used_at``, one whose create naming the environment keeps it, one
that prepares a definition anew on each call, lists nothing, keeps an environment past the
retention, or reports a prepare whose primitive raised done or as another failure.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentRef, SandboxError

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_prepared import check_prepared_environment
from tai42_kit.sandbox.environment_ledger import EnvironmentLedger, EnvironmentUse
from tai42_kit.sandbox.prepared import PreparedEnvironments

from .fakes import FAKE_CONFORMANCE_CONFIG, FakeSandbox


async def _keeping_last_used_at[T](ledger: EnvironmentLedger, cache_key: str, act: Callable[[], Awaitable[T]]) -> T:
    """Run ``act``, then write back the ``last_used_at`` the row of ``cache_key`` held before it."""
    row_key = ledger._row_key(cache_key)
    async with ledger._store.client() as redis:
        before = await cast("Any", redis.hget(row_key, "last_used_at"))
    done = await act()
    if before:
        async with ledger._store.client() as redis:
            await cast("Any", redis.hset(row_key, "last_used_at", before))
    return done


class _HitKeepingEnvironments(PreparedEnvironments):
    """A store whose prepare returns the cached ref with ``last_used_at`` unmoved."""

    async def prepare(self, sandbox: ManagedSandbox, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        return await _keeping_last_used_at(
            self._ledger,
            environment.cache_key,
            lambda: super(_HitKeepingEnvironments, self).prepare(sandbox, environment),
        )


class _UseKeepingLedger(EnvironmentLedger):
    """A ledger whose use of an environment by a create leaves its ``last_used_at`` unmoved."""

    async def use(self, cache_key: str) -> EnvironmentUse:
        return await _keeping_last_used_at(self, cache_key, lambda: super(_UseKeepingLedger, self).use(cache_key))


def _with_environments(store: type[PreparedEnvironments]) -> FakeSandbox:
    sandbox = FakeSandbox()
    sandbox.prepared_environments = store(
        sandbox.environment_ledger, sandbox.session_ledger, now=lambda: sandbox._now()
    )
    return with_permissive_policy(sandbox)


async def test_a_prepare_s_hit_that_does_not_move_last_used_at_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare's hit did not move"):
        await check_prepared_environment(_with_environments(_HitKeepingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_create_that_does_not_move_the_last_used_at_of_its_environment_is_caught() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    sandbox.environment_ledger = _UseKeepingLedger(sandbox._store, now=lambda: sandbox._now())
    with pytest.raises(AssertionError, match="a create naming a prepared environment did not move"):
        await check_prepared_environment(sandbox, FAKE_CONFORMANCE_CONFIG)


class _AnewEnvironments(PreparedEnvironments):
    """A store whose prepare answers each call with a ref of its own."""

    async def prepare(self, sandbox: ManagedSandbox, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        ref = await super().prepare(sandbox, environment)
        return ref.model_copy(update={"ref": f"{ref.ref}-{uuid.uuid4().hex}"})


class _UnlistingEnvironments(PreparedEnvironments):
    """A store that lists no prepared environment."""

    async def list_ready(self) -> list[PreparedEnvironmentRef]:
        return []


class _RetainingEnvironments(PreparedEnvironments):
    """A store whose retention removes nothing."""

    async def remove_expired(self, sandbox: ManagedSandbox) -> list[str]:
        return []


class _FailureSwallowingEnvironments(PreparedEnvironments):
    """A store whose prepare reports done when its primitive raised."""

    async def prepare(self, sandbox: ManagedSandbox, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        try:
            return await super().prepare(sandbox, environment)
        except SandboxError:
            return PreparedEnvironmentRef(cache_key=environment.cache_key, ref="unprepared")


class _FailureReplacingEnvironments(PreparedEnvironments):
    """A store whose prepare raises a failure of its own in place of its primitive's."""

    async def prepare(self, sandbox: ManagedSandbox, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        try:
            return await super().prepare(sandbox, environment)
        except SandboxError as failed:
            raise SandboxError("the prepare failed") from failed


async def test_a_second_prepare_of_one_definition_that_is_not_the_cached_ref_is_caught() -> None:
    with pytest.raises(AssertionError, match="a second prepare of one definition did not return the cached ref"):
        await check_prepared_environment(_with_environments(_AnewEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_prepared_environment_that_is_not_listed_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepared environment was not listed"):
        await check_prepared_environment(_with_environments(_UnlistingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_retention_that_keeps_an_environment_no_row_names_is_caught() -> None:
    with pytest.raises(AssertionError, match="the retention kept an environment past it that no row names"):
        await check_prepared_environment(_with_environments(_RetainingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_prepare_whose_primitive_raised_reported_done_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare whose primitive raised reported done"):
        await check_prepared_environment(_with_environments(_FailureSwallowingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_prepare_whose_primitive_raised_raising_another_failure_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare that raised after its claim did not keep its class"):
        await check_prepared_environment(_with_environments(_FailureReplacingEnvironments), FAKE_CONFORMANCE_CONFIG)
