"""The checks on a create that does not reach its running session have teeth: each FAILS loudly
against a provider that breaks exactly the property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_create` against deliberately
non-conformant fakes: one that leaves or drops a failed create's row, drops the failure of its end,
recovers nothing, runs a session with no prepared environment in place of the one it lacks,
leaves standing the compute of a create taken over, brings up a second compute of a row over a
leftover, removes what stands on its key without renewing its claim, goes on past a renewal that
raised, raises an error of its own in place of its renewal's, answers every end of a compute as
made, or, naming each ephemeral compute its own, fails on a persistent leftover under its key's
name or removes it without renewing its claim; or, over a persistent leftover under its key's
name, comes up beside it after renewing its claim, or comes up beside it without renewing and
ends it once its session is made.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Sequence

import pytest
from tai42_contract.sandbox import SandboxEnvironmentNotReadyError, SandboxError, SandboxSessionSpec

from tai42_kit.sandbox import (
    ClaimLostError,
    ClaimRenewal,
    KitSandboxSession,
    ListedCompute,
    ManagedSandbox,
    ProviderRef,
    ReadyEnvironment,
    SandboxConformanceConfig,
)
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_create import (
    check_a_create_on_an_environment_not_ready,
    check_a_create_over_a_leftover_compute,
    check_a_create_over_a_leftover_under_the_key_s_name,
    check_a_create_taken_over,
    check_a_create_whose_end_fails_too,
    check_a_create_whose_primitive_raises,
    check_a_creator_whose_claim_lapsed_removes_nothing,
    check_a_wake_on_an_environment_not_ready,
    check_a_wake_whose_creator_stops,
    check_a_wake_whose_end_fails_too,
    check_a_wake_whose_primitive_raises,
)
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose, with_permissive_policy
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.session_create import creating_row
from tai42_kit.time_testing import in_virtual_time

from .broken_fakes import IdleRecoverySandbox, RowDroppingSandbox
from .fakes import EphemeralOwnNameSandbox, FakeSandbox, fake_config


class _RowLeavingSandbox(FakeSandbox):
    """A provider whose failed create leaves a ``creating`` row on its key."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxError:
            await self.session_ledger.take_for_create(creating_row(self, spec), Claim.new(60))
            raise


class _EndFailureDroppingSandbox(FakeSandbox):
    """A provider whose failed create says nothing of the failure of its end."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxError as failed:
            failed.__notes__ = []
            raise


class _EnvironmentIgnoringSandbox(FakeSandbox):
    """A provider that runs the session on an image where the environment its spec names is not ready."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxEnvironmentNotReadyError:
            on_an_image = {"prepared_environment": None, "image": "fake:image"}
            return await super().create_session(spec.model_copy(update=on_an_image))


class _NeverEndingSandbox(FakeSandbox):
    """A provider whose end of a compute leaves it standing."""

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        return True


class _EveryEndClaimingSandbox(FakeSandbox):
    """A provider that answers each end of a compute as made, one already gone too."""

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        await super()._destroy_compute(provider_ref)
        return True


class _ComputeDoublingSandbox(EphemeralOwnNameSandbox):
    """A provider whose create brings up a second compute of its row beside the one it returns."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        await super()._create_compute(row, spec, way_host_addresses, environment, renew)
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


class _RenewalSkippingSandbox(FakeSandbox):
    """A provider that removes what stands on its key without renewing its creator's claim."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        return await super()._create_compute(row, spec, way_host_addresses, environment, no_claim_to_lose)


class _OwnNameRenewalSkippingSandbox(_RenewalSkippingSandbox, EphemeralOwnNameSandbox):
    """A provider naming each ephemeral compute its own that removes its key's leftover without renewing its claim."""


class _ConflictFailingSandbox(EphemeralOwnNameSandbox):
    """A provider naming each ephemeral compute its own whose create fails on a compute standing under its name."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if self.computes_under_the_name_of(row.workspace_key, spec.durability):
            raise SandboxError("conflict: the name is in use")
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


class _BesideComingSandbox(FakeSandbox):
    """A provider whose create can come up beside the computes standing under its key's name."""

    def __init__(self) -> None:
        super().__init__()
        self._beside = False

    def computes_under_the_name_of(self, workspace_key: str, durability: str) -> list[ListedCompute]:
        return [] if self._beside else super().computes_under_the_name_of(workspace_key, durability)

    async def _create_beside(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
    ) -> ProviderRef:
        self._beside = True
        try:
            return await super()._create_compute(row, spec, way_host_addresses, environment, no_claim_to_lose)
        finally:
            self._beside = False


class _LostClaimSwallowingSandbox(_BesideComingSandbox):
    """A provider that renews its claim at what stands on its key, swallows the lost claim and comes up beside it."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if not self.computes_under_the_name_of(row.workspace_key, spec.durability):
            return await super()._create_compute(row, spec, way_host_addresses, environment, renew)
        with contextlib.suppress(ClaimLostError):
            await renew()
        return await self._create_beside(row, spec, way_host_addresses, environment)


class _LeftoverKeepingSandbox(_BesideComingSandbox):
    """A provider that renews its claim at a compute standing under its key's name, then comes up beside it."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if self.computes_under_the_name_of(row.workspace_key, spec.durability):
            await renew()
        return await self._create_beside(row, spec, way_host_addresses, environment)


class _LateTidyingSandbox(_BesideComingSandbox):
    """A provider that, never renewing its claim, comes up beside a compute standing under its key's name and
    ends that compute only once its session is made."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        return await self._create_beside(row, spec, way_host_addresses, environment)

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        session = await super().create_session(spec)
        for listed in self.objects_of(str(spec.workspace_key)):
            if listed.row_id != session.id:
                await self._destroy_compute(listed.provider_ref)
        return session


class _RenewalErrorReplacingSandbox(FakeSandbox):
    """A provider that raises an error of its own in place of the one its renewal raised."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        try:
            return await super()._create_compute(row, spec, way_host_addresses, environment, renew)
        except ClaimLostError as lost:
            raise SandboxError("the create could not go on") from lost


async def _drive(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]], sandbox: FakeSandbox
) -> None:
    await check(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_failed_create_that_leaves_its_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create whose primitive raised did not leave workspace conf-raise as"):
        await _drive(check_a_create_whose_primitive_raises, _RowLeavingSandbox())


async def test_a_failed_wake_that_drops_its_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a wake whose primitive raised did not leave workspace"):
        await _drive(check_a_wake_whose_primitive_raises, RowDroppingSandbox())


_END_FAILS = pytest.mark.parametrize(
    ("check", "create"),
    [(check_a_create_whose_end_fails_too, "a create"), (check_a_wake_whose_end_fails_too, "a wake")],
)


@_END_FAILS
async def test_a_failed_create_that_drops_the_failure_of_its_end_is_caught(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]], create: str
) -> None:
    with pytest.raises(AssertionError, match=f"{create} whose end failed too did not raise the failure of its end"):
        await _drive(check, _EndFailureDroppingSandbox())


@_END_FAILS
async def test_a_recovery_that_leaves_the_compute_of_a_failed_create_is_caught(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]], create: str
) -> None:
    with pytest.raises(AssertionError, match=f"the recovery after {create} whose end failed too left a compute"):
        await _drive(check, IdleRecoverySandbox())


@in_virtual_time
async def test_a_recovery_that_leaves_the_row_of_a_stopped_creator_is_caught() -> None:
    with pytest.raises(AssertionError, match="the recovery of a wake whose creator stopped did not leave workspace"):
        await _drive(check_a_wake_whose_creator_stops, IdleRecoverySandbox())


@pytest.mark.parametrize(
    ("check", "create"),
    [
        (check_a_create_on_an_environment_not_ready, "a create"),
        (check_a_wake_on_an_environment_not_ready, "a wake"),
    ],
)
async def test_a_session_run_without_the_environment_it_names_is_caught(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]], create: str
) -> None:
    with pytest.raises(AssertionError, match=f"{create} on an environment that is not ready was not refused"):
        await _drive(check, _EnvironmentIgnoringSandbox())


async def test_a_create_taken_over_that_leaves_its_compute_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create another worker took over left a compute standing"):
        await _drive(check_a_create_taken_over, _NeverEndingSandbox())


async def test_a_create_over_a_leftover_that_brings_up_a_second_compute_of_its_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a create over a leftover compute left other computes on its key"):
        await _drive(check_a_create_over_a_leftover_compute, _ComputeDoublingSandbox())


async def test_an_end_of_a_compute_already_gone_answered_as_made_is_caught() -> None:
    with pytest.raises(AssertionError, match="the end of a compute that no longer stood was answered as made"):
        await _drive(check_a_create_over_a_leftover_compute, _EveryEndClaimingSandbox())


async def test_a_lapsed_creator_that_removes_the_compute_standing_on_its_key_is_caught() -> None:
    with pytest.raises(AssertionError, match="a creator whose claim lapsed over a compute standing on its key removed"):
        await _drive(check_a_creator_whose_claim_lapsed_removes_nothing, _RenewalSkippingSandbox())


async def test_a_lapsed_creator_that_swallows_its_lost_claim_and_comes_up_beside_is_caught() -> None:
    with pytest.raises(AssertionError, match="a creator whose claim lapsed over a compute standing on its key went on"):
        await _drive(check_a_creator_whose_claim_lapsed_removes_nothing, _LostClaimSwallowingSandbox())


async def test_a_lapsed_creator_that_raises_another_error_in_place_of_its_renewal_s_is_caught() -> None:
    with pytest.raises(AssertionError, match="did not raise its renewal's error: SandboxError"):
        await _drive(check_a_creator_whose_claim_lapsed_removes_nothing, _RenewalErrorReplacingSandbox())


async def test_a_create_that_fails_on_a_leftover_under_its_key_s_name_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"did not raise its renewal's error: SandboxError\('conflict"):
        await _drive(check_a_create_over_a_leftover_under_the_key_s_name, _ConflictFailingSandbox())


async def test_a_create_that_removes_a_leftover_under_its_key_s_name_without_renewing_is_caught() -> None:
    with pytest.raises(AssertionError, match="a creator whose claim lapsed over a compute standing on its key removed"):
        await _drive(check_a_create_over_a_leftover_under_the_key_s_name, _OwnNameRenewalSkippingSandbox())


async def test_a_create_that_comes_up_beside_a_leftover_under_its_key_s_name_is_caught() -> None:
    with pytest.raises(AssertionError, match="did not leave its row's one compute on its key"):
        await _drive(check_a_create_over_a_leftover_under_the_key_s_name, _LeftoverKeepingSandbox())


async def test_a_create_under_its_key_s_name_that_makes_a_compute_without_renewing_is_caught() -> None:
    with pytest.raises(AssertionError, match="under the key's name, made a compute without renewing its claim"):
        await _drive(check_a_create_over_a_leftover_under_the_key_s_name, _LateTidyingSandbox())
