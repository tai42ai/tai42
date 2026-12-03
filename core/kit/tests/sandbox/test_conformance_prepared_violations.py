"""The prepared-environment check has teeth: it FAILS loudly against a sandbox whose use of a
prepared environment leaves its ``last_used_at`` where it was.

These drive :func:`check_prepared_environment` against deliberately non-conformant fakes: one
whose prepare's hit keeps ``last_used_at``, one whose create naming the environment keeps it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentRef

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_prepared import check_prepared_environment
from tai42_kit.sandbox.prepared import PreparedEnvironments

from .fakes import FAKE_CONFORMANCE_CONFIG, FakeSandbox, with_permissive_policy


async def _keeping_last_used_at[T](store: PreparedEnvironments, cache_key: str, act: Callable[[], Awaitable[T]]) -> T:
    """Run ``act``, then write back the ``last_used_at`` the row of ``cache_key`` held before it."""
    row_key = store._row_key(cache_key)
    async with store._store.client() as redis:
        before = await cast("Any", redis.hget(row_key, "last_used_at"))
    done = await act()
    if before:
        async with store._store.client() as redis:
            await cast("Any", redis.hset(row_key, "last_used_at", before))
    return done


class _HitKeepingEnvironments(PreparedEnvironments):
    """A store whose prepare returns the cached ref with ``last_used_at`` unmoved."""

    async def prepare(self, sandbox: ManagedSandbox, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        return await _keeping_last_used_at(
            self, environment.cache_key, lambda: super(_HitKeepingEnvironments, self).prepare(sandbox, environment)
        )


class _CreateKeepingEnvironments(PreparedEnvironments):
    """A store whose create naming an environment leaves its ``last_used_at`` unmoved."""

    async def use_for_create(self, ref: PreparedEnvironmentRef) -> None:
        await _keeping_last_used_at(
            self, ref.cache_key, lambda: super(_CreateKeepingEnvironments, self).use_for_create(ref)
        )


def _with_environments(store: type[PreparedEnvironments]) -> FakeSandbox:
    sandbox = FakeSandbox()
    sandbox.prepared_environments = store(sandbox._store, sandbox.session_ledger, now=lambda: sandbox._now())
    return with_permissive_policy(sandbox)


async def test_a_prepare_s_hit_that_does_not_move_last_used_at_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare's hit did not move"):
        await check_prepared_environment(_with_environments(_HitKeepingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_create_that_does_not_move_the_last_used_at_of_its_environment_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create naming a prepared environment did not move"):
        await check_prepared_environment(_with_environments(_CreateKeepingEnvironments), FAKE_CONFORMANCE_CONFIG)
