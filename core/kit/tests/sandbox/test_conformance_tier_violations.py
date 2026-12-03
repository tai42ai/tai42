"""The tier checks have teeth: the reach probe passes a provider whose tiers reach what each tier
means and FAILS loudly against one whose tier reaches a target it must not, or misses one it must.

These drive :func:`tai42_kit.sandbox.conformance_tiers.check_declared_tiers` against a fake that
declares tiers and answers the probe's dial from a scripted reach per tier. The allow-list check
passes a provider that enforces the list and one that refuses with the contract's text, and FAILS
against one that refuses with another.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import ClassVar

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SandboxNetwork, SandboxSessionSpec, SandboxSpecRejectedError

from tai42_kit.sandbox import KitSandboxSession, SandboxConformanceConfig, TierProbe, permissive_policy
from tai42_kit.sandbox.conformance_tiers import check_declared_tiers, check_egress_allow_list
from tai42_kit.sandbox.session import ManagedSandboxSession

from .fakes import FakeSandbox, FakeSandboxSession, fake_config

_LOOPBACK = "127.0.0.1:9"
_RESOLVER = "resolver.test:53"
_ENGINE_HOST = "engine.test:443"
_PRIVATE = "10.0.0.5:80"
_PUBLIC = "203.0.113.7:80"

_PROBE = TierProbe(
    argv=lambda address: ["dial", address],
    loopback=_LOOPBACK,
    resolver=_RESOLVER,
    engine_host=_ENGINE_HOST,
    private=_PRIVATE,
    public=_PUBLIC,
)

# What each tier reaches on a provider that holds every tier as it is meant.
_HONOURED: dict[str, frozenset[str]] = {
    "none": frozenset({_LOOPBACK, _RESOLVER, _ENGINE_HOST}),
    "internal": frozenset({_LOOPBACK, _RESOLVER, _ENGINE_HOST, _PRIVATE}),
    "egress": frozenset({_LOOPBACK, _RESOLVER, _ENGINE_HOST, _PUBLIC}),
}


class _DialingSession(FakeSandboxSession):
    """A session whose ``dial <address>`` exits 0 where its tier reaches the address."""

    reach: frozenset[str] = frozenset()
    dialed: list[str]

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None,
        env: dict[str, SecretStr] | None,
        stdin: bytes | None,
        timeout_seconds: float,
    ) -> ExecResult:
        if argv[0] != "dial":
            return await super()._run(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)
        self.dialed.append(argv[1])
        return ExecResult(exit_code=0 if argv[1] in self.reach else 1, stdout="", stderr="")


class _TieredSandbox(FakeSandbox):
    """A provider declaring ``tiers``, each session reaching what ``reach`` scripts for its tier."""

    session_cls: ClassVar[type[FakeSandboxSession]] = _DialingSession

    def __init__(self, tiers: Sequence[SandboxNetwork], reach: Mapping[str, frozenset[str]]) -> None:
        super().__init__()
        self._tiers = list(tiers)
        self._reach = dict(reach)
        self.dialed: dict[str, list[str]] = {}

    @property
    def network_tiers(self) -> list[SandboxNetwork]:
        return self._tiers

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        session = await super()._create_session_resources(spec)
        assert isinstance(session, _DialingSession)
        session.reach = self._reach[spec.network]
        session.dialed = self.dialed.setdefault(spec.network, [])
        return session


def _tiered(tiers: Sequence[SandboxNetwork], reach: Mapping[str, frozenset[str]]) -> _TieredSandbox:
    sandbox = _TieredSandbox(tiers, reach)
    sandbox.bind_policy(permissive_policy())
    return sandbox


def _config(sandbox: _TieredSandbox, probe: TierProbe | None = _PROBE) -> SandboxConformanceConfig:
    return fake_config(sandbox, check_network_tiers=True, tier_probe=probe)


async def test_tiers_reaching_what_each_means_pass() -> None:
    sandbox = _tiered(["none", "internal", "egress"], _HONOURED)
    await check_declared_tiers(sandbox, _config(sandbox))
    assert sandbox.dialed == {
        "none": [_LOOPBACK, _RESOLVER, _ENGINE_HOST, _PRIVATE, _PUBLIC],
        "internal": [_LOOPBACK, _RESOLVER, _ENGINE_HOST, _PRIVATE, _PUBLIC],
        "egress": [_LOOPBACK, _ENGINE_HOST, _PRIVATE, _PUBLIC],
    }


@pytest.mark.parametrize(
    ("tier", "reach", "caught"),
    [
        ("none", _HONOURED["none"] | {_PUBLIC}, f"a session on the 'none' tier reached its public target {_PUBLIC}"),
        (
            "none",
            _HONOURED["none"] - {_RESOLVER},
            f"a session on the 'none' tier did not reach its resolver target {_RESOLVER}",
        ),
        (
            "internal",
            _HONOURED["internal"] - {_ENGINE_HOST},
            f"a session on the 'internal' tier did not reach its engine_host target {_ENGINE_HOST}",
        ),
        (
            "internal",
            _HONOURED["internal"] | {_PUBLIC},
            f"a session on the 'internal' tier reached its public target {_PUBLIC}",
        ),
        (
            "egress",
            _HONOURED["egress"] | {_PRIVATE},
            f"a session on the 'egress' tier reached its private target {_PRIVATE}",
        ),
        (
            "egress",
            _HONOURED["egress"] - {_ENGINE_HOST},
            f"a session on the 'egress' tier did not reach its engine_host target {_ENGINE_HOST}",
        ),
    ],
)
async def test_a_tier_reaching_past_or_short_of_its_meaning_is_caught(
    tier: SandboxNetwork, reach: frozenset[str], caught: str
) -> None:
    sandbox = _tiered([tier], {**_HONOURED, tier: reach})
    with pytest.raises(AssertionError) as failed:
        await check_declared_tiers(sandbox, _config(sandbox))
    assert str(failed.value) == caught


async def test_declared_tiers_with_no_probe_are_caught() -> None:
    sandbox = _tiered(["none"], _HONOURED)
    with pytest.raises(AssertionError, match="gives the suite no tier probe"):
        await check_declared_tiers(sandbox, _config(sandbox, probe=None))


async def test_a_tier_the_contract_does_not_know_is_caught() -> None:
    sandbox = _tiered(["none", "open"], _HONOURED)  # pyright: ignore[reportArgumentType]
    with pytest.raises(AssertionError, match=r"tiers the contract does not know: \['open'\]"):
        await check_declared_tiers(sandbox, _config(sandbox))


class _AllowListEnforcingSandbox(FakeSandbox):
    """A provider that enforces the egress allow-list."""

    @property
    def enforces_egress_allow_list(self) -> bool:
        return True


class _OtherTextAllowListSandbox(FakeSandbox):
    """A provider that refuses an egress spec under the allow-list with a text of its own."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        if self.sandbox_settings().egress_allow:
            raise SandboxSpecRejectedError("no allow-list here")
        return await super().create_session(spec)


async def test_a_provider_enforcing_the_allow_list_creates_under_it() -> None:
    sandbox = _AllowListEnforcingSandbox()
    sandbox.bind_policy(permissive_policy())
    await check_egress_allow_list(sandbox, fake_config(sandbox))
    assert [spec.workspace_key for spec in sandbox.created_specs] == ["conf-allow"]


async def test_a_provider_refusing_under_the_allow_list_with_the_contract_s_text_passes() -> None:
    sandbox = FakeSandbox()
    sandbox.bind_policy(permissive_policy())
    await check_egress_allow_list(sandbox, fake_config(sandbox))
    assert sandbox.created_specs == []


async def test_an_allow_list_refusal_with_another_text_is_caught() -> None:
    sandbox = _OtherTextAllowListSandbox()
    sandbox.bind_policy(permissive_policy())
    with pytest.raises(AssertionError, match="the allow-list refusal is not the contract's text: no allow-list here"):
        await check_egress_allow_list(sandbox, fake_config(sandbox))
