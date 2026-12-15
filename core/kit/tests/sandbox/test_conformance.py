"""The conformance suite, run as a test against the in-memory fake.

A run that returns is the certification of every item it does not name left out: the shipped
:class:`ManagedSandbox` base gives the fake, which writes only its primitives, the whole session
lifecycle. The fake runs it offering every facet, and again naming each ephemeral compute its own;
taking no cap and preparing no environment; and keeping no persistent session, lacking the verbs a
config may name refused and its home path unchecked. Each run names the items it left out.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import socket

import pytest
from tai42_contract.sandbox import ProviderCapabilities

import tai42_kit.sandbox
from tai42_kit.sandbox import SandboxSettings, run_sandbox_conformance
from tai42_kit.sandbox.conformance import _ITEMS
from tai42_kit.sandbox.conformance_harness import REFUSABLE_VERBS

from . import fake_network
from .fake_network import INTERNAL_CIDRS, NETWORK_PROBE
from .fakes import (
    EphemeralOwnNameSandbox,
    FakeSandbox,
    NetworkSandbox,
    VerbLackingSandbox,
    fake_config,
    session_spec,
)


def _left_out(need: str, reason: str) -> list[str]:
    """The lines of the items whose first need is ``need``."""
    return [f"{item.check.__name__} left out: {reason}" for item in _ITEMS if item.needs[:1] == (need,)]


_NETWORK_OFF = _left_out("network", "the config gives no network probe")


async def test_the_fake_offering_every_facet_is_certified_on_every_item(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", fake_network.getaddrinfo)
    sandbox = NetworkSandbox(reject_caps=False, settings=SandboxSettings(internal_cidrs=INTERNAL_CIDRS))
    assert await run_sandbox_conformance(sandbox, fake_config(sandbox, network_probe=NETWORK_PROBE)) == []


class _NetworkEphemeralOwnNameSandbox(EphemeralOwnNameSandbox, NetworkSandbox):
    """A provider that names each ephemeral compute its own and offers every network facet."""


async def test_a_provider_whose_ephemeral_create_meets_no_conflict_on_its_name_is_certified_on_every_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", fake_network.getaddrinfo)
    sandbox = _NetworkEphemeralOwnNameSandbox(
        reject_caps=False, settings=SandboxSettings(internal_cidrs=INTERNAL_CIDRS)
    )
    assert await run_sandbox_conformance(sandbox, fake_config(sandbox, network_probe=NETWORK_PROBE)) == []


class _NoEnvironmentSandbox(FakeSandbox):
    """A provider that keeps persistent sessions and prepares no environment."""

    _prepare_environment = VerbLackingSandbox._prepare_environment
    _remove_environment = VerbLackingSandbox._remove_environment

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"environment": None})


async def test_a_provider_that_takes_no_cap_and_prepares_no_environment_is_certified_on_their_refusals() -> None:
    sandbox = _NoEnvironmentSandbox()
    config = fake_config(sandbox, reject_specs=[session_spec(workspace_key="capped", cpu=1.0)])
    without = _left_out("environment", "the provider prepares no environment")
    assert len(without) == 2
    assert await run_sandbox_conformance(sandbox, config) == [*without, *_NETWORK_OFF]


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


def test_every_check_the_suite_s_modules_define_is_one_of_its_items_once() -> None:
    defined = sorted(
        f"{module.__name__}.{name}"
        for info in pkgutil.iter_modules(tai42_kit.sandbox.__path__)
        if info.name.startswith("conformance_")
        for module in [importlib.import_module(f"tai42_kit.sandbox.{info.name}")]
        for name, member in vars(module).items()
        if name.startswith("check_") and inspect.isfunction(member) and member.__module__ == module.__name__
    )
    assert sorted(f"{item.check.__module__}.{item.check.__name__}" for item in _ITEMS) == defined
