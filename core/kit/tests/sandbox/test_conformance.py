"""The conformance suite, run as a test against the in-memory fake.

A run that returns is the certification of every item it does not name left out: the shipped
:class:`ManagedSandbox` base gives the fake, which writes only its primitives, the whole session
lifecycle. The fake runs it offering every facet, and again naming each ephemeral compute its own;
taking no cap and preparing no environment; and keeping no persistent session, lacking the verbs a
config may name refused and its home path unchecked. Each run names the items it left out. An item
driven alone binds the suite's policy itself and names itself where its config leaves it out. The
prepared-environment item, the wake's facets item and the two recovery items on prepared environments
run too on a directory form that runs no custom image.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Awaitable, Callable, Sequence

import pytest
from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

import tai42_kit.sandbox
from tai42_kit.sandbox import (
    SANDBOX_CONFORMANCE_ITEMS,
    ClaimRenewal,
    ProviderRef,
    ReadyEnvironment,
    run_sandbox_conformance,
)
from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_disks import check_a_wake_applies_each_facet_of_the_new_spec
from tai42_kit.sandbox.conformance_env import check_prepared_environment
from tai42_kit.sandbox.conformance_harness import REFUSABLE_VERBS, SandboxConformanceConfig, with_permissive_policy
from tai42_kit.sandbox.conformance_ledger import (
    check_recovery_leaves_an_environment_prepared_since_it_read_the_rows,
    check_recovery_removes_an_environment_no_prepare_holds,
)
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.time_testing import in_virtual_time

from .fakes import (
    EphemeralOwnNameSandbox,
    FakeSandbox,
    NetworkSandbox,
    VerbLackingSandbox,
    fake_config,
    network_probe_config,
    on_the_private_network,
    session_spec,
)


def _left_out(need: str, reason: str) -> list[str]:
    """The lines of the items whose first need is ``need``."""
    return [f"{item.name} left out: {reason}" for item in SANDBOX_CONFORMANCE_ITEMS if item.needs[:1] == (need,)]


_NETWORK_OFF = _left_out("network", "the config gives no network probe")


class _NetworkEphemeralOwnNameSandbox(EphemeralOwnNameSandbox, NetworkSandbox):
    """A provider that names each ephemeral compute its own and offers every network facet."""


@pytest.mark.usefixtures("platform_resolver")
@pytest.mark.parametrize(
    "sandbox_cls",
    [NetworkSandbox, _NetworkEphemeralOwnNameSandbox],
    ids=["the-fake", "ephemeral-own-name"],
)
async def test_a_provider_offering_every_facet_is_certified_on_every_item(sandbox_cls: type[NetworkSandbox]) -> None:
    sandbox = on_the_private_network(sandbox_cls, reject_caps=False)
    assert await run_sandbox_conformance(sandbox, network_probe_config(sandbox)) == []


class _NoEnvironmentSandbox(FakeSandbox):
    """A provider that keeps persistent sessions and prepares no environment."""

    _prepare_environment = VerbLackingSandbox._prepare_environment
    _environment_stands = VerbLackingSandbox._environment_stands
    _remove_environment = VerbLackingSandbox._remove_environment

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"environment": None})


async def test_a_provider_that_takes_no_cap_and_prepares_no_environment_is_certified_on_their_refusals() -> None:
    sandbox = _NoEnvironmentSandbox()
    config = fake_config(sandbox, reject_specs=[session_spec(workspace_key="capped", cpu=1.0)])
    without = _left_out("environment", "the provider prepares no environment")
    assert len(without) == 5
    assert await run_sandbox_conformance(sandbox, config) == [*without, *_NETWORK_OFF]


class _DirectoryFormSandbox(FakeSandbox):
    """A provider whose environments are directories built on the platform's images: it runs no custom image."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"environment": SandboxEnvironmentCapability(form="directory")})


@in_virtual_time
@pytest.mark.parametrize(
    "check",
    [
        check_prepared_environment,
        check_a_wake_applies_each_facet_of_the_new_spec,
        check_recovery_leaves_an_environment_prepared_since_it_read_the_rows,
        check_recovery_removes_an_environment_no_prepare_holds,
    ],
)
async def test_the_prepared_environment_wake_and_recovery_items_pass_on_a_provider_that_runs_no_custom_image(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    sandbox = _DirectoryFormSandbox()
    await check(with_permissive_policy(sandbox), fake_config(sandbox))


@in_virtual_time
async def test_a_provider_of_no_persistent_session_is_certified_on_the_refusal_and_names_what_is_left_out() -> None:
    sandbox = VerbLackingSandbox(supports_persistent=False)
    config = fake_config(
        sandbox,
        reject_specs=[session_spec(workspace_key="persist", durability="persistent")],
        check_persistent_survives=False,
        check_home_path=False,
        refused_verbs=REFUSABLE_VERBS,
    )
    persistent = _left_out("persistent", "the provider keeps no persistent session")
    environment = _left_out("environment", "the provider prepares no environment")
    home_path = ["check_the_home_is_at_the_spec_s_home_path left out: the config turns the home path check off"]
    left_out = await run_sandbox_conformance(sandbox, config)
    assert sorted(left_out) == sorted([*persistent, *environment, *home_path, *_NETWORK_OFF])


# The one path a provider that mounts the home at a fixed path puts every session's home at.
_ONE_HOME = "/home/fixed-home"


class _OneHomeSandbox(FakeSandbox):
    """A provider that mounts every session's home at one path and refuses a spec naming another."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if spec.home_path != _ONE_HOME:
            raise SandboxSpecRejectedError(f"the home is mounted at {_ONE_HOME}, the spec asks {spec.home_path}")
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


async def test_a_provider_that_mounts_the_home_at_one_path_is_certified_at_the_home_its_config_names() -> None:
    sandbox = _OneHomeSandbox()
    config = fake_config(sandbox, home_path=_ONE_HOME, check_home_path=False)
    home_path = ["check_the_home_is_at_the_spec_s_home_path left out: the config turns the home path check off"]
    assert sorted(await run_sandbox_conformance(sandbox, config)) == sorted([*home_path, *_NETWORK_OFF])


async def test_an_item_driven_alone_binds_the_permissive_policy_and_runs_its_check() -> None:
    sandbox = FakeSandbox()
    item = next(item for item in SANDBOX_CONFORMANCE_ITEMS if item.name == "check_exec_and_env")
    assert await item.run(sandbox, fake_config(sandbox)) is None


async def test_an_item_driven_alone_that_the_config_leaves_out_names_itself_and_its_reason() -> None:
    item = next(item for item in SANDBOX_CONFORMANCE_ITEMS if item.needs[:1] == ("network",))
    sandbox = FakeSandbox()
    assert await item.run(sandbox, fake_config(sandbox)) == f"{item.name} left out: the config gives no network probe"


async def test_the_item_on_a_session_s_ports_is_left_out_where_the_config_gives_no_network_probe() -> None:
    [item] = [item for item in SANDBOX_CONFORMANCE_ITEMS if item.name == "check_a_session_s_port_is_its_own"]
    sandbox = FakeSandbox()
    assert item.needs == ("network",)
    assert await item.run(sandbox, fake_config(sandbox)) == f"{item.name} left out: the config gives no network probe"


def test_every_check_the_suite_s_modules_define_is_one_of_its_items_once() -> None:
    defined = sorted(
        f"{module.__name__}.{name}"
        for info in pkgutil.iter_modules(tai42_kit.sandbox.__path__)
        if info.name.startswith("conformance_")
        for module in [importlib.import_module(f"tai42_kit.sandbox.{info.name}")]
        for name, member in vars(module).items()
        if name.startswith("check_") and inspect.isfunction(member) and member.__module__ == module.__name__
    )
    assert sorted(f"{item.check.__module__}.{item.check.__name__}" for item in SANDBOX_CONFORMANCE_ITEMS) == defined
