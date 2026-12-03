"""The conformance suite, run as a test against the in-memory fake.

An empty return is the certification: the shipped :class:`ManagedSandbox` base
gives the fake — which writes only its runtime primitives — the whole session
lifecycle, the three credential channels, the interactive seam,
workspace-path resolution, TTL reap, persistent-vs-ephemeral survival, and loud
spec rejection. The single-tier variant proves the parameterized persistent-reject
case.
"""

from __future__ import annotations

from tai42_contract.sandbox import SandboxSessionSpec

from tai42_kit.sandbox import run_sandbox_conformance
from tai42_kit.sandbox.conformance_harness import REFUSABLE_VERBS

from .fakes import FakeSandbox, VerbLackingSandbox, fake_config


def _capped_spec() -> SandboxSessionSpec:
    return SandboxSessionSpec(
        image="fake:image",
        workspace_key="capped",
        durability="ephemeral",
        network="egress",
        ttl_seconds=300,
        cpu=1.0,
    )


def _persistent_spec() -> SandboxSessionSpec:
    return SandboxSessionSpec(
        image="fake:image",
        workspace_key="persist",
        durability="persistent",
        network="egress",
        ttl_seconds=300,
    )


async def test_the_fake_is_certified() -> None:
    sandbox = FakeSandbox()
    await run_sandbox_conformance(
        sandbox, fake_config(sandbox, reject_specs=[_capped_spec()], check_network_tiers=True)
    )


async def test_a_single_tier_provider_rejects_persistent() -> None:
    # A provider with no durable storage sets check_persistent_survives=False and
    # lists a persistent spec among its reject cases; the suite drives that path.
    sandbox = FakeSandbox(supports_persistent=False)
    config = fake_config(sandbox, reject_specs=[_capped_spec(), _persistent_spec()], check_persistent_survives=False)
    await run_sandbox_conformance(sandbox, config)


async def test_a_provider_that_lacks_every_refusable_verb_and_names_them_refused_is_certified() -> None:
    sandbox = VerbLackingSandbox()
    config = fake_config(sandbox, reject_specs=[_capped_spec()], refused_verbs=REFUSABLE_VERBS)
    await run_sandbox_conformance(sandbox, config)
