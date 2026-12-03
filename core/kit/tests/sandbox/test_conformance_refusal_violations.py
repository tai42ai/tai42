"""The refusals check has teeth: it FAILS loudly against a provider that breaks exactly the
refusal or failure it certifies.

These drive :func:`check_refusals_and_failures` against deliberately non-conformant fakes: one
that refuses with another text, takes a spec it cannot honour or fails it instead of refusing,
reaps a session with no TTL, drops a session's expiry, refuses a failed primitive, raises another
failure for it, or reports a reap whose end failed done.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxRefusedError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import KitSandboxSession, ManagedSandboxSession, SandboxConformanceConfig
from tai42_kit.sandbox.conformance_refusals import check_refusals_and_failures

from .fakes import EveryRowReapingSandbox, ExpiryDroppingSandbox, FakeSandbox, fake_config, with_permissive_policy


def _capped_spec() -> SandboxSessionSpec:
    return SandboxSessionSpec(
        image="fake:image", workspace_key="capped", durability="ephemeral", network="egress", ttl_seconds=300, cpu=1.0
    )


class _OtherTextSandbox(FakeSandbox):
    """A provider whose refusal of a gone session carries another text."""

    async def get_session(self, session_id: str) -> KitSandboxSession:
        raise SandboxRefusedError("no such session")


class _CapFailingSandbox(FakeSandbox):
    """A provider that fails a spec with caps it cannot enforce instead of refusing it."""

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        if spec.cpu is not None:
            raise SandboxError("the caps could not be applied")
        return await super()._create_session_resources(spec)


class _FailureRefusingSandbox(FakeSandbox):
    """A provider that turns a create's failure into a refusal."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxRefusedError:
            raise
        except SandboxError as failed:
            raise SandboxSpecRejectedError(str(failed)) from failed


class _FailureReplacingSandbox(FakeSandbox):
    """A provider that raises a failure of its own in place of a create's failure."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxRefusedError:
            raise
        except SandboxError as failed:
            raise SandboxError("the create failed") from failed


class _FailureSwallowingReapSandbox(FakeSandbox):
    """A provider whose reap reports done when an end of an expired session failed."""

    async def reap(self) -> list[str]:
        try:
            return await super().reap()
        except SandboxError:
            return []


def _refusals_config(sandbox: FakeSandbox) -> SandboxConformanceConfig:
    return fake_config(sandbox, reject_specs=[_capped_spec()])


async def _check(sandbox: FakeSandbox) -> None:
    await check_refusals_and_failures(with_permissive_policy(sandbox), _refusals_config(sandbox))


async def test_a_refusal_with_another_text_is_caught() -> None:
    with pytest.raises(AssertionError, match="the refusal of a gone session does not carry the contract's text"):
        await _check(_OtherTextSandbox())


async def test_a_spec_the_provider_cannot_honour_but_takes_is_caught() -> None:
    with pytest.raises(AssertionError, match="a facet the provider cannot honour was not refused"):
        await _check(FakeSandbox(reject_caps=False))


async def test_a_spec_the_provider_cannot_honour_and_fails_is_caught() -> None:
    with pytest.raises(AssertionError, match="a facet the provider cannot honour raised a failure, not a refusal"):
        await _check(_CapFailingSandbox())


async def test_a_reap_of_a_session_with_no_ttl_is_caught() -> None:
    with pytest.raises(AssertionError, match="a session with no TTL was reaped"):
        await _check(EveryRowReapingSandbox())


async def test_a_failed_primitive_raised_as_a_refusal_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create whose primitive failed raised a refusal, not a failure"):
        await _check(_FailureRefusingSandbox())


async def test_a_failed_primitive_raised_as_another_failure_fails_the_check_with_it() -> None:
    with pytest.raises(SandboxError, match=r"^the create failed$"):
        await _check(_FailureReplacingSandbox())


async def test_a_reap_whose_end_failed_reported_done_is_caught() -> None:
    with pytest.raises(AssertionError, match="a reap whose end of an expired session failed reported done"):
        await _check(_FailureSwallowingReapSandbox())


async def test_a_session_created_with_a_ttl_whose_info_carries_no_expiry_is_caught() -> None:
    with pytest.raises(AssertionError, match="a session created with a TTL reports no expires_at"):
        await _check(ExpiryDroppingSandbox())
