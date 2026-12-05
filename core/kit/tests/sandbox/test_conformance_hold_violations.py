"""The key's-hold checks have teeth: each FAILS loudly against a provider that breaks exactly the
hold property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_holds` against deliberately
non-conformant fakes: one that refuses a create over a held key with another text or creates it on
another key, drops a session's expiry, reaps what a touch moved or reaps nothing, reports a touch on
a gone row done, or reports a sleep whose primitive raised done or as another failure.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox import KitSandboxSession
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_holds import (
    check_an_act_whose_primitive_raises,
    check_create_over_a_held_key,
    check_touch_against_a_reap,
)

from .fakes import (
    EveryRowReapingSandbox,
    ExpiryDroppingSandbox,
    FakeSandbox,
    NothingReapingSandbox,
    fake_config,
)


class _OtherTextHeldSandbox(FakeSandbox):
    """A provider whose refusal of a create over a running key names the row asleep."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxWorkspaceHeldError as refused:
            raise SandboxWorkspaceHeldError(refused.workspace_key, "asleep") from refused


class _KeyMovingSandbox(FakeSandbox):
    """A provider that creates a session over a held key on another key instead of refusing it."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxWorkspaceHeldError:
            return await super().create_session(spec.model_copy(update={"workspace_key": f"{spec.workspace_key}-2"}))


class _GoneTouchSandbox(FakeSandbox):
    """A provider whose touch of a gone row reports done."""

    async def touch_session(self, session: KitSandboxSession) -> None:
        try:
            await super().touch_session(session)
        except SandboxSessionNotFoundError:
            return


class _FailureSwallowingSleepSandbox(FakeSandbox):
    """A provider whose sleep reports done when its primitive raised."""

    async def sleep_session(self, session_id: str) -> None:
        try:
            await super().sleep_session(session_id)
        except SandboxError:
            return


class _FailureReplacingSleepSandbox(FakeSandbox):
    """A provider whose sleep raises a failure of its own in place of its primitive's."""

    async def sleep_session(self, session_id: str) -> None:
        try:
            await super().sleep_session(session_id)
        except SandboxError as failed:
            raise SandboxError("the sleep failed") from failed


async def _check_create_over_a_held_key(sandbox: FakeSandbox) -> None:
    await check_create_over_a_held_key(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_held_key_s_refusal_with_another_text_is_caught() -> None:
    with pytest.raises(AssertionError, match="a refused create does not carry the contract's text"):
        await _check_create_over_a_held_key(_OtherTextHeldSandbox())


async def test_a_create_over_a_held_key_that_is_not_refused_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create over the held key conf-held was not refused"):
        await _check_create_over_a_held_key(_KeyMovingSandbox())


async def test_a_reap_of_a_row_a_touch_had_just_moved_is_caught() -> None:
    sandbox = EveryRowReapingSandbox()
    with pytest.raises(AssertionError, match="a reap ended a row a touch had just moved"):
        await check_touch_against_a_reap(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_reap_that_ends_no_expired_session_is_caught() -> None:
    sandbox = NothingReapingSandbox()
    with pytest.raises(AssertionError, match="an expired session was not reaped"):
        await check_touch_against_a_reap(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_touch_on_a_gone_row_reported_done_is_caught() -> None:
    sandbox = _GoneTouchSandbox()
    with pytest.raises(AssertionError, match="a touch on a row that is not running was reported done"):
        await check_touch_against_a_reap(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_sleep_whose_primitive_raised_reported_done_is_caught() -> None:
    sandbox = _FailureSwallowingSleepSandbox()
    with pytest.raises(AssertionError, match="a sleep whose primitive raised reported done"):
        await check_an_act_whose_primitive_raises(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_sleep_whose_primitive_raised_raising_another_failure_fails_the_check_with_it() -> None:
    sandbox = _FailureReplacingSleepSandbox()
    with pytest.raises(SandboxError, match=r"^the sleep failed$"):
        await check_an_act_whose_primitive_raises(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_session_whose_info_carries_no_expiry_is_caught() -> None:
    sandbox = ExpiryDroppingSandbox()
    with pytest.raises(AssertionError, match="a session with a TTL has no expires_at"):
        await check_touch_against_a_reap(with_permissive_policy(sandbox), fake_config(sandbox))
