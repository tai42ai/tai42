"""The prepared-environment checks of the sandbox conformance suite: the cache, its claim and its retention.

A second prepare of one definition returns the cached ref; a slow prepare renews its
``preparing`` claim and a caller meanwhile waits for it; a claim whose preparer stopped lapses and
the next caller prepares; a prepare refused or failed after its claim was taken removes its claim
and raises with its class kept; the retention removes an environment past it that no row names
and keeps one a row names. A provider the config names refusing ``prepare_environment`` is
asserted refused, its claim removed so the next caller is refused at once too.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any, cast

from tai42_contract.sandbox import PreparedEnvironment, SandboxError, SandboxSessionSpec, SandboxSpecRejectedError

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.claims import Hold, HoldKind, new_token
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    delayed,
    expect_refused,
    moved_clock,
    overridden_settings,
    raising,
    wrapped_primitive,
)

_SHORT_TIMEOUT_SECONDS = 0.6
_PREPARE_FAILURE = SandboxError("the conformance suite failed this prepare")


def _environment(config: SandboxConformanceConfig, tag: str) -> PreparedEnvironment:
    return PreparedEnvironment(image=f"{config.image}#{tag}", home_path="/home/conformance")


async def check_prepared_environment(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The cache, the ``preparing`` claim renewed and lapsed, and the retention."""
    if "prepare_environment" in config.refused_verbs:
        refused = _environment(config, "x")
        await expect_refused(sandbox, "prepare_environment", sandbox.prepare_environment(refused))
        await expect_refused(
            sandbox, "prepare_environment", asyncio.wait_for(sandbox.prepare_environment(refused), timeout=5)
        )
        return
    await _check_a_prepare_that_raises_after_its_claim(sandbox, config)
    cached = _environment(config, "cached")
    first = await sandbox.prepare_environment(cached)
    if await sandbox.prepare_environment(cached) != first:
        raise AssertionError("a second prepare of one definition did not return the cached ref")
    if first not in await sandbox.list_prepared_environments():
        raise AssertionError("a prepared environment was not listed")

    slow = _environment(config, "slow")
    with (
        overridden_settings(sandbox, prepare_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
        wrapped_primitive(sandbox, "_prepare_environment", delayed(_SHORT_TIMEOUT_SECONDS * 2)),
    ):
        refs = await asyncio.gather(sandbox.prepare_environment(slow), sandbox.prepare_environment(slow))
    if refs[0] != refs[1]:
        raise AssertionError("two callers preparing one key at once did not share one ref")

    lapsing = _environment(config, "lapsing")
    stale = Hold(kind=HoldKind.PREPARE, token=new_token())
    taken = await sandbox.prepared_environments._take(
        lapsing.cache_key, stale, timeout=0.1, expect="absent", last_used_at="", act="prepare"
    )
    if taken != "taken":
        raise AssertionError("the suite could not plant a stopped preparer's claim")
    ref = await asyncio.wait_for(sandbox.prepare_environment(lapsing), timeout=30)
    if ref.cache_key != lapsing.cache_key:
        raise AssertionError("a prepare after a lapsed claim did not prepare the definition")

    session = await sandbox.create_session(
        SandboxSessionSpec(
            prepared_environment=first, workspace_key="conf-env", durability="ephemeral", ttl_seconds=300
        )
    )
    try:
        retention = sandbox.sandbox_settings().prepared_environment_retention_seconds
        with moved_clock(sandbox, sandbox._now() + timedelta(seconds=retention * 2)):
            removed = await sandbox.remove_expired_prepared_environments()
        if first.cache_key in removed:
            raise AssertionError("the retention removed an environment a row names")
        if ref.cache_key not in removed:
            raise AssertionError("the retention kept an environment past it that no row names")
    finally:
        await session.destroy()


async def _check_a_prepare_that_raises_after_its_claim(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A prepare refused, then one failed, after its claim was taken: each raises its class, the claim removed."""
    environment = _environment(config, "raising")
    for error in (SandboxSpecRejectedError("the conformance suite refused this prepare"), _PREPARE_FAILURE):
        with wrapped_primitive(sandbox, "_prepare_environment", raising(error)):
            try:
                await sandbox.prepare_environment(environment)
            except SandboxError as raised:
                if type(raised) is not type(error) or str(raised) != str(error):
                    raise AssertionError(
                        f"a prepare that raised after its claim did not keep its class: {raised}"
                    ) from raised
            else:
                raise AssertionError("a prepare whose primitive raised reported done")
        store = sandbox._store
        async with store.client() as redis:
            left = await cast("Any", redis.get(store.key("envhold", environment.cache_key)))
        if left is not None:
            raise AssertionError("a prepare that raised after its claim left its claim")
    ref = await asyncio.wait_for(sandbox.prepare_environment(environment), timeout=30)
    if ref.cache_key != environment.cache_key:
        raise AssertionError("a prepare after a raised one did not prepare the definition")
