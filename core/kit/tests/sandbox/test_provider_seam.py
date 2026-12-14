"""The provider seam: what the kit answers for an act a provider does not implement, and what it requires."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from tai42_contract import ErrorKind, error_kind
from tai42_contract.sandbox import (
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import ManagedSandbox, SandboxDiskGoneError, SandboxSettings
from tai42_kit.sandbox.conformance_harness import with_permissive_policy

from .seam_provider import BareSandbox, DeclaringSandbox, prepared_spec, seam_spec

_DEFINITION = PreparedEnvironment(image="img:1", home_path="/home/user")


@pytest.mark.parametrize(
    "act", ["_create_compute", "_session", "_destroy_compute", "_list_objects", "dispatch_settings"]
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
        ("prepare_environment", lambda sandbox: sandbox._prepare_environment(_DEFINITION, _DEFINITION.cache_key)),
        ("the removal of a prepared environment", lambda sandbox: sandbox._remove_environment("sha256:abc")),
    ],
    ids=["ensure-disks", "remove-disks", "prepare-environment", "remove-environment"],
)
async def test_an_act_a_provider_does_not_implement_is_refused_naming_it(
    verb: str, act: Callable[[ManagedSandbox], Awaitable[object]]
) -> None:
    with pytest.raises(SandboxVerbNotSupportedError) as refused:
        await act(BareSandbox())

    assert str(refused.value) == f"{verb}: not supported by BareSandbox"


async def test_a_provider_with_no_work_of_its_own_in_the_compute_materialises_nothing() -> None:
    sandbox = BareSandbox()

    await sandbox._materialise_environment({"id": "c-1"}, seam_spec())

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


# -- the facets a create reads ------------------------------------------------------------------


async def _refusal_of(sandbox: ManagedSandbox, spec: object) -> str:
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await with_permissive_policy(sandbox).create_session(spec)  # pyright: ignore[reportArgumentType]
    assert await sandbox.session_ledger.list_rows() == []
    return str(refused.value)


async def test_a_prepared_environment_is_refused_where_the_provider_declares_none() -> None:
    assert await _refusal_of(DeclaringSandbox(), prepared_spec()) == (
        "provider cannot honor prepared_environment: it prepares no environment"
    )


async def test_an_egress_session_is_refused_under_an_allow_list_the_provider_does_not_declare() -> None:
    sandbox = DeclaringSandbox()
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["example.com"])

    assert (
        await _refusal_of(sandbox, seam_spec(network="egress")) == "this provider cannot enforce an egress allow-list"
    )


async def test_the_facets_a_provider_declares_pass_its_create_s_checks() -> None:
    sandbox = DeclaringSandbox()
    sandbox._sandbox_settings_override = SandboxSettings(egress_allow=["example.com"])
    sandbox.declared = ProviderCapabilities(
        egress_allow_list=True, environment=SandboxEnvironmentCapability(form="directory")
    )
    spec = prepared_spec()
    policy = with_permissive_policy(sandbox)._require_policy()

    resolved = sandbox._enforce_policy(spec, policy, await sandbox.capabilities())

    assert (resolved.prepared_environment, resolved.network) == (spec.prepared_environment, "egress")


async def test_capabilities_that_cannot_be_read_fail_the_create_before_the_ledger_is_written() -> None:
    class _Unreadable(BareSandbox):
        async def capabilities(self) -> ProviderCapabilities:
            raise OSError("the runtime does not answer")

    sandbox = with_permissive_policy(_Unreadable())

    with pytest.raises(OSError, match="the runtime does not answer"):
        await sandbox.create_session(seam_spec())
    assert await sandbox.session_ledger.list_rows() == []
