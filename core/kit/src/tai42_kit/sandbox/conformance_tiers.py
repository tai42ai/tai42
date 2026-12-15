"""The tier and allow-list checks of the sandbox conformance suite.

A provider declares the network tiers it enforces as the contract means them and whether it
enforces the egress allow-list. While the allow-list is set, an ``egress`` spec on a provider that
cannot enforce it is refused with the contract's text. Each declared tier's reach is probed from
inside a session (:func:`expect_reach`).
"""

from __future__ import annotations

from typing import get_args

from tai42_contract.sandbox import SandboxNetwork, SandboxSession, SandboxSpecRejectedError

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    overridden_settings,
)
from tai42_kit.sandbox.reach_in_force import apply_reach

# A public range, so the list's one entry builds with no name to resolve.
_ALLOWED = "192.0.2.0/24"

# Per tier, each probe target (a ``TierProbe`` field) and whether the tier reaches it; a target a
# tier's row leaves out has no reach the tier's meaning fixes, and is not dialed.
_REACH: dict[str, tuple[tuple[str, bool], ...]] = {
    "none": (("loopback", True), ("resolver", True), ("engine_host", True), ("private", False), ("public", False)),
    "internal": (("loopback", True), ("resolver", True), ("engine_host", True), ("private", True), ("public", False)),
    "egress": (("loopback", True), ("engine_host", True), ("private", False), ("public", True)),
}


async def check_declared_tiers(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A probe proves the reach of each tier the provider offers."""
    for tier in get_args(SandboxNetwork):
        if tier in config.supports.tiers:
            spec = conformance_spec(config, workspace_key=f"conf-tier-{tier}").model_copy(update={"network": tier})
            session = await sandbox.create_session(spec)
            try:
                await expect_reach(session, config, tier, f"a session on the {tier!r} tier")
            finally:
                await session.destroy()


async def expect_reach(session: SandboxSession, config: SandboxConformanceConfig, tier: str, what: str) -> None:
    """Probe from inside ``session``, which is ``what``, that it reaches what ``tier`` means and nothing past it."""
    probe = config.tier_probe
    if probe is None:
        raise AssertionError("a provider that declares tiers gives the suite no tier probe")
    for target, expected in _REACH[tier]:
        address = getattr(probe, target)
        result = await session.exec(list(probe.argv(address)), timeout_seconds=60)
        if (result.exit_code == 0) != expected:
            reach = "reached" if result.exit_code == 0 else "did not reach"
            raise AssertionError(f"{what} {reach} its {target} target {address}")


async def check_egress_allow_list(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """While the reach in force is a list's, an ``egress`` spec is enforced or refused with the contract's text."""
    try:
        with overridden_settings(sandbox, egress_allow=[_ALLOWED]):
            await apply_reach(sandbox, dict, tick=False)
            await _create_under_the_list(sandbox, config)
    finally:
        await apply_reach(sandbox, dict, tick=False)


async def _create_under_the_list(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    spec = conformance_spec(config, workspace_key="conf-allow")
    if config.supports.egress_allow_list:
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
