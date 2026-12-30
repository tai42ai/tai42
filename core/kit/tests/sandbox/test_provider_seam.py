"""The provider seam: what the kit answers for an act a provider does not implement, and what it requires."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from ipaddress import ip_network

import pytest
from tai42_contract import ErrorKind, error_kind
from tai42_contract.sandbox import (
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import ManagedSandbox, ReadyEnvironment, SandboxDiskGoneError, permissive_policy
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose, with_permissive_policy
from tai42_kit.sandbox.create_checks import check_offered, resolve_spec
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.reach_in_force import put_reach_in_force

from .seam_provider import BareSandbox, DeclaringSandbox, prepared_spec, seam_spec

# The tiers and the isolation a permissive policy's egress session needs.
_SERVING = ProviderCapabilities(tiers=frozenset({"egress"}), isolation=frozenset({"none"}))
_DEFINITION = PreparedEnvironment(image="img:1", home_path="/home/user")


@pytest.mark.parametrize(
    "act",
    ["_create_compute", "_session", "_destroy_compute", "_list_objects", "_apply_reach_policy", "dispatch_settings"],
)
def test_a_provider_without_an_act_every_provider_has_cannot_be_built(act: str) -> None:
    incomplete = type("Incomplete", (BareSandbox,), {act: getattr(ManagedSandbox, act)})

    with pytest.raises(TypeError, match=act):
        incomplete()


@pytest.mark.parametrize(
    ("verb", "act"),
    [
        ("the disks of a persistent session", lambda sandbox: sandbox._ensure_disks("ws-1", seam_spec())),
        ("remove_workspace", lambda sandbox: sandbox._remove_disks("ws-1")),
        (
            "prepare_environment",
            lambda sandbox: sandbox._prepare_environment(
                _DEFINITION, _DEFINITION.cache_key, no_claim_to_lose, isolation="none"
            ),
        ),
        (
            "the check of a prepared environment",
            lambda sandbox: sandbox._environment_stands("sha256:abc", ReadyEnvironment(mount=None, provider_ref={})),
        ),
        ("the removal of a prepared environment", lambda sandbox: sandbox._remove_environment("sha256:abc")),
    ],
    ids=["ensure-disks", "remove-disks", "prepare-environment", "environment-stands", "remove-environment"],
)
async def test_an_act_a_provider_does_not_implement_is_refused_naming_it(
    verb: str, act: Callable[[ManagedSandbox], Awaitable[object]]
) -> None:
    with pytest.raises(SandboxVerbNotSupportedError) as refused:
        await act(BareSandbox())

    assert str(refused.value) == f"{verb}: not supported by BareSandbox"


async def test_a_provider_with_no_work_of_its_own_in_the_compute_materialises_nothing() -> None:
    sandbox = BareSandbox()

    await sandbox._materialise_environment({"id": "c-1"}, seam_spec(), None, no_claim_to_lose)

    assert sandbox.acts == []


async def test_a_provider_that_reports_no_caps_says_so_for_each() -> None:
    cpu, memory = await BareSandbox()._describe_compute({"id": "c-1"})

    for reading in (cpu, memory):
        assert (reading.value, reading.reason) == (None, "BareSandbox does not report it")


async def test_a_provider_that_declares_nothing_offers_nothing() -> None:
    assert await BareSandbox().capabilities() == ProviderCapabilities()


@pytest.mark.parametrize("disk", ["workspace", "home"])
def test_a_disk_gone_is_a_failure_naming_the_disk(disk: str) -> None:
    gone = SandboxDiskGoneError(disk)  # pyright: ignore[reportArgumentType]

    assert gone.disk == disk
    assert str(gone) == f"the {disk} disk does not stand"
    assert error_kind(gone) is ErrorKind.UPSTREAM_ERROR


@pytest.mark.parametrize("disk", ["workspace", "home"])
def test_a_disk_whose_removal_is_under_way_is_a_failure_naming_the_removal(disk: str) -> None:
    gone = SandboxDiskGoneError(disk, removing=True)  # pyright: ignore[reportArgumentType]

    assert gone.disk == disk
    assert str(gone) == f"the {disk} disk is being removed"
    assert error_kind(gone) is ErrorKind.UPSTREAM_ERROR


# -- the facets a create reads ------------------------------------------------------------------


async def _refusal_of(sandbox: ManagedSandbox, spec: object) -> str:
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await with_permissive_policy(sandbox).create_session(spec)  # pyright: ignore[reportArgumentType]
    assert await sandbox.session_ledger.list_rows() == []
    return str(refused.value)


async def test_a_prepared_environment_is_refused_where_the_provider_declares_none() -> None:
    sandbox = DeclaringSandbox()
    sandbox.declared = _SERVING
    assert await _refusal_of(sandbox, prepared_spec()) == (
        "provider cannot honor prepared_environment: it prepares no environment"
    )


async def test_an_egress_session_is_refused_under_an_allow_list_the_provider_does_not_declare() -> None:
    sandbox = DeclaringSandbox()
    sandbox.declared = _SERVING
    allowed = ReachEntry("192.0.2.0/24", (ip_network("192.0.2.0/24"),))
    put_reach_in_force(ReachPolicy(allow_list=(allowed,), engine_hosts=(), unread_kinds=()))

    assert (
        await _refusal_of(sandbox, seam_spec(network="egress")) == "this provider cannot enforce an egress allow-list"
    )


def test_the_facets_a_provider_declares_pass_its_create_s_checks() -> None:
    declared = _SERVING.model_copy(
        update={"egress_allow_list": True, "environment": SandboxEnvironmentCapability(form="directory")}
    )
    spec = prepared_spec()

    resolved = resolve_spec(spec, permissive_policy())
    check_offered(resolved, declared, egress_allow_list=True, internal_cidrs=False)

    assert (resolved.prepared_environment, resolved.network) == (spec.prepared_environment, "egress")


async def test_capabilities_that_cannot_be_read_fail_the_create_before_the_ledger_is_written() -> None:
    class _Unreadable(BareSandbox):
        async def capabilities(self) -> ProviderCapabilities:
            raise OSError("the runtime does not answer")

    sandbox = with_permissive_policy(_Unreadable())

    with pytest.raises(SandboxError, match=r"^the runtime does not answer$") as raised:
        await sandbox.create_session(seam_spec())
    assert isinstance(raised.value.__cause__, OSError)
    assert await sandbox.session_ledger.list_rows() == []
