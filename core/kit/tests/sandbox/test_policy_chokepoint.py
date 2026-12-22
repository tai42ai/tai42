"""The bound :class:`SandboxPolicy` at the kit's two acts that take it: a session create and a prepare.

Every consumer flows through ``create_session``, which enforces the policy, and
``prepare_environment``, which enforces its isolation floor, each BEFORE the
provider primitive runs. Each violation is a LOUD
:class:`SandboxSpecRejectedError` (never a silent clamp or downgrade); an unbound
policy is a loud programming error at both; and the isolation reaches the
provider as a concrete level: a create's resolved effective one, a prepare's floor.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxError,
    SandboxIsolation,
    SandboxNetwork,
    SandboxPolicy,
    SandboxSpecRejectedError,
)

from .fakes import FakeSandbox, session_spec

_DEFINITION = PreparedEnvironment(image="img:1", home_path="/home/user")


class _UnisolatedSandbox(FakeSandbox):
    """The fake reaching no isolation above ``none``."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"isolation": frozenset({"none"})})


def _policy(
    *,
    egress: SandboxNetwork = "egress",
    isolation: SandboxIsolation = "none",
    scrub_transcript: bool = False,
    durable: bool = True,
) -> SandboxPolicy:
    return SandboxPolicy(egress=egress, isolation=isolation, scrub_transcript=scrub_transcript, durable=durable)


async def test_no_policy_bound_is_a_loud_programming_error() -> None:
    sandbox = FakeSandbox()
    with pytest.raises(SandboxError, match="no sandbox policy is bound") as raised:
        await sandbox.create_session(session_spec())
    assert isinstance(raised.value.__cause__, RuntimeError)


async def test_network_looser_than_the_ceiling_is_rejected() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(egress="internal"))
    with pytest.raises(SandboxSpecRejectedError, match="looser than the egress ceiling"):
        await sandbox.create_session(session_spec(network="egress"))


async def test_network_at_or_tighter_than_the_ceiling_is_accepted() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(egress="egress"))
    await sandbox.create_session(session_spec(network="internal"))


async def test_isolation_below_the_floor_is_rejected() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(isolation="vm"))
    with pytest.raises(SandboxSpecRejectedError, match="below the floor"):
        await sandbox.create_session(session_spec(isolation="container"))


async def test_unset_isolation_inherits_the_floor_as_a_concrete_level() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(isolation="container"))
    await sandbox.create_session(session_spec(isolation=None))
    assert sandbox.created_specs[-1].isolation == "container"


@pytest.mark.parametrize("floor", ["none", "container", "vm"])
async def test_a_prepare_hands_the_provider_the_floor_of_the_bound_policy(floor: SandboxIsolation) -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(isolation=floor))
    await sandbox.prepare_environment(_DEFINITION)
    assert sandbox.prepare_isolations == [floor]


@pytest.mark.parametrize("floor", ["container", "vm"])
async def test_a_prepare_at_a_floor_the_provider_does_not_reach_is_refused_with_nothing_written(
    floor: SandboxIsolation,
) -> None:
    sandbox = _UnisolatedSandbox()
    sandbox.bind_policy(_policy(isolation=floor))
    with pytest.raises(SandboxSpecRejectedError, match=f"^this provider does not reach the isolation {floor}$"):
        await sandbox.prepare_environment(_DEFINITION)
    assert sandbox.prepare_calls == 0
    assert await sandbox.environment_ledger.list_rows() == []


async def test_a_prepare_with_no_policy_bound_is_a_loud_programming_error_with_nothing_written() -> None:
    sandbox = FakeSandbox()
    with pytest.raises(SandboxError, match="no sandbox policy is bound") as raised:
        await sandbox.prepare_environment(_DEFINITION)
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert await sandbox.environment_ledger.list_rows() == []


async def test_isolation_at_or_above_the_floor_is_requested_verbatim() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(isolation="none"))
    await sandbox.create_session(session_spec(isolation="vm"))
    assert sandbox.created_specs[-1].isolation == "vm"


async def test_persistent_while_durable_off_is_rejected_before_the_primitive() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(durable=False))
    with pytest.raises(SandboxSpecRejectedError, match="durable workspaces are disabled"):
        await sandbox.create_session(session_spec(durability="persistent"))
    assert sandbox.created_specs == []  # rejected before the provider primitive ran


async def test_persistent_while_durable_on_is_accepted() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(_policy(durable=True))
    await sandbox.create_session(session_spec(durability="persistent"))


async def test_scrub_transcript_is_not_a_create_time_gate() -> None:
    # It is carried on the policy for the consumer to read, never enforced here.
    for scrub in (True, False):
        sandbox = FakeSandbox()
        sandbox.bind_policy(_policy(scrub_transcript=scrub))
        session = await sandbox.create_session(session_spec(workspace_key=f"scrub-{scrub}"))
        # The session carries the policy it runs under: the one place a consumer reads the flag.
        assert session.policy.scrub_transcript is scrub
