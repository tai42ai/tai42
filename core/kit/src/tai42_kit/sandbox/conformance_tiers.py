"""The tier and allow-list checks of the sandbox conformance suite.

A provider declares the network tiers it enforces as the contract means them and whether it
enforces the egress allow-list. While the allow-list is set, an ``egress`` spec on a provider that
cannot enforce it is refused with the contract's text. Each declared tier's reach is probed from
inside a session.
"""

from __future__ import annotations

from typing import get_args

from tai42_contract.sandbox import SandboxNetwork, SandboxSpecRejectedError

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    TierProbe,
    conformance_spec,
    overridden_settings,
)

# Per tier, each probe target (a ``TierProbe`` field) and whether the tier reaches it; a target a
# tier's row leaves out has no reach the tier's meaning fixes, and is not dialed.
_REACH: dict[str, tuple[tuple[str, bool], ...]] = {
    "none": (("loopback", True), ("resolver", True), ("engine_host", True), ("private", False), ("public", False)),
    "internal": (("loopback", True), ("resolver", True), ("engine_host", True), ("private", True), ("public", False)),
    "egress": (("loopback", True), ("engine_host", True), ("private", False), ("public", True)),
}


async def check_declared_tiers(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The provider's declaration names contract tiers only, and a probe proves each declared tier's reach."""
    tiers = sandbox.network_tiers
    unknown = [tier for tier in tiers if tier not in get_args(SandboxNetwork)]
    if unknown:
        raise AssertionError(f"the provider declares tiers the contract does not know: {unknown}")
    if not tiers:
        return
    probe = config.tier_probe
    if probe is None:
        raise AssertionError("a provider that declares tiers gives the suite no tier probe")
    for tier in tiers:
        await _probe_reach(sandbox, config, tier, probe)


async def _probe_reach(sandbox: ManagedSandbox, config: SandboxConformanceConfig, tier: str, probe: TierProbe) -> None:
    spec = conformance_spec(config, workspace_key=f"conf-tier-{tier}").model_copy(update={"network": tier})
    session = await sandbox.create_session(spec)
    try:
        for target, expected in _REACH[tier]:
            address = getattr(probe, target)
            result = await session.exec(list(probe.argv(address)), timeout_seconds=60)
            if (result.exit_code == 0) != expected:
                reach = "reached" if result.exit_code == 0 else "did not reach"
                raise AssertionError(f"a session on the {tier!r} tier {reach} its {target} target {address}")
    finally:
        await session.destroy()


async def check_egress_allow_list(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """While the allow-list is set, an ``egress`` spec is enforced or refused with the contract's text."""
    with overridden_settings(sandbox, egress_allow=["allowed.example.com"]):
        spec = conformance_spec(config, workspace_key="conf-allow")
        if sandbox.enforces_egress_allow_list:
            session = await sandbox.create_session(spec)
            await session.destroy()
            return
        try:
            await sandbox.create_session(spec)
        except SandboxSpecRejectedError as refused:
            if str(refused) != "this provider cannot enforce an egress allow-list":
                raise AssertionError(f"the allow-list refusal is not the contract's text: {refused}") from refused
            return
    raise AssertionError("an egress spec was created while the allow-list is set on a provider that cannot enforce it")
