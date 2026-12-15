"""The tier checks have teeth: the reach probe passes a provider whose tiers reach what each tier
means and FAILS loudly against one whose tier reaches a target it must not, or misses one it must.

These drive :func:`tai42_kit.sandbox.conformance_tiers.check_declared_tiers` against a fake that
offers the tiers given and answers the probe's dial from a scripted reach per tier. The allow-list
check passes a provider that enforces the list and one that refuses with the contract's text, and
FAILS against one that refuses with another.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import pytest
from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxNetwork,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox import KitSandboxSession, SandboxConformanceConfig, TierProbe
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_tiers import check_declared_tiers, check_egress_allow_list

from .fakes import (
    ENGINE_HOST,
    HONOURED_REACH,
    LOOPBACK,
    PRIVATE,
    PUBLIC,
    RESOLVER,
    TIER_PROBE,
    FakeSandbox,
    fake_config,
)


class _TieredSandbox(FakeSandbox):
    """A provider offering ``tiers``, each session reaching what ``reach`` scripts for its tier."""

    def __init__(self, tiers: Sequence[SandboxNetwork], reach: Mapping[str, frozenset[str]]) -> None:
        super().__init__()
        self._tiers = frozenset(tiers)
        self.reach = reach

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"tiers": self._tiers})

    def dialed(self) -> dict[str, list[str]]:
        """The addresses the sessions of each tier dialed, in order."""
        tiers = [spec.network for spec in self.created_specs]
        commands = [[line.split() for line in session.command_lines] for session in self.sessions.values()]
        return {
            tier: [words[-1] for words in lines if words[-2] == "dial"]
            for tier, lines in zip(tiers, commands, strict=True)
        }


def _tiered(tiers: Sequence[SandboxNetwork], reach: Mapping[str, frozenset[str]]) -> _TieredSandbox:
    return with_permissive_policy(_TieredSandbox(tiers, reach))


def _config(sandbox: _TieredSandbox, probe: TierProbe | None = TIER_PROBE) -> SandboxConformanceConfig:
    return fake_config(sandbox, check_network_tiers=True, tier_probe=probe)


async def test_tiers_reaching_what_each_means_pass() -> None:
    sandbox = _tiered(["none", "internal", "egress"], HONOURED_REACH)
    await check_declared_tiers(sandbox, _config(sandbox))
    assert sandbox.dialed() == {
        "none": [LOOPBACK, RESOLVER, ENGINE_HOST, PRIVATE, PUBLIC],
        "internal": [LOOPBACK, RESOLVER, ENGINE_HOST, PRIVATE, PUBLIC],
        "egress": [LOOPBACK, ENGINE_HOST, PRIVATE, PUBLIC],
    }


@pytest.mark.parametrize(
    ("tier", "reach", "caught"),
    [
        ("none", HONOURED_REACH["none"] | {PUBLIC}, f"a session on the 'none' tier reached its public target {PUBLIC}"),
        (
            "none",
            HONOURED_REACH["none"] - {RESOLVER},
            f"a session on the 'none' tier did not reach its resolver target {RESOLVER}",
        ),
        (
            "internal",
            HONOURED_REACH["internal"] - {ENGINE_HOST},
            f"a session on the 'internal' tier did not reach its engine_host target {ENGINE_HOST}",
        ),
        (
            "internal",
            HONOURED_REACH["internal"] | {PUBLIC},
            f"a session on the 'internal' tier reached its public target {PUBLIC}",
        ),
        (
            "egress",
            HONOURED_REACH["egress"] | {PRIVATE},
            f"a session on the 'egress' tier reached its private target {PRIVATE}",
        ),
        (
            "egress",
            HONOURED_REACH["egress"] - {ENGINE_HOST},
            f"a session on the 'egress' tier did not reach its engine_host target {ENGINE_HOST}",
        ),
    ],
)
async def test_a_tier_reaching_past_or_short_of_its_meaning_is_caught(
    tier: SandboxNetwork, reach: frozenset[str], caught: str
) -> None:
    sandbox = _tiered([tier], {**HONOURED_REACH, tier: reach})
    with pytest.raises(AssertionError) as failed:
        await check_declared_tiers(sandbox, _config(sandbox))
    assert str(failed.value) == caught


async def test_declared_tiers_with_no_probe_are_caught() -> None:
    sandbox = _tiered(["none"], HONOURED_REACH)
    with pytest.raises(AssertionError, match="gives the suite no tier probe"):
        await check_declared_tiers(sandbox, _config(sandbox, probe=None))


class _AllowListEnforcingSandbox(FakeSandbox):
    """A provider that enforces the egress allow-list."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"egress_allow_list": True})


class _OtherTextAllowListSandbox(FakeSandbox):
    """A provider that refuses an egress spec under the allow-list with a text of its own."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        if self.sandbox_settings().egress_allow:
            raise SandboxSpecRejectedError("no allow-list here")
        return await super().create_session(spec)


async def test_a_provider_enforcing_the_allow_list_creates_under_it() -> None:
    sandbox = with_permissive_policy(_AllowListEnforcingSandbox())
    await check_egress_allow_list(sandbox, fake_config(sandbox))
    assert [spec.workspace_key for spec in sandbox.created_specs] == ["conf-allow"]


async def test_a_provider_refusing_under_the_allow_list_with_the_contract_s_text_passes() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await check_egress_allow_list(sandbox, fake_config(sandbox))
    assert sandbox.created_specs == []


async def test_an_allow_list_refusal_with_another_text_is_caught() -> None:
    sandbox = with_permissive_policy(_OtherTextAllowListSandbox())
    with pytest.raises(AssertionError, match="the allow-list refusal is not the contract's text: no allow-list here"):
        await check_egress_allow_list(sandbox, fake_config(sandbox))
