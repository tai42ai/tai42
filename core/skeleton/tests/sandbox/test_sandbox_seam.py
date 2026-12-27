"""The skeleton sandbox seam: the holder, the resolved-policy binding, the facade
accessor, and the identity door.

Mirrors the backend holder suite plus the sandbox-specific seams: register binds the
resolved :class:`SandboxPolicy` onto the provider via the kit ``bind_policy``, the
``sandbox_policy()`` accessor returns that SAME resolved policy and is callable with NO
provider registered, and ``sandbox_info()["policy"]`` reflects the same values (accessor
== door) and is present even with no provider.
"""

from __future__ import annotations

import socket
from collections.abc import Sequence

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironmentRef,
    ProviderCapabilities,
    SandboxPolicy,
    SandboxSessionSpec,
    SandboxUnavailableError,
)
from tai42_kit.net.name_lookup_testing import lookup_answering
from tai42_kit.sandbox import (
    ClaimRenewal,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDispatchSettings,
    apply_reach,
    reach_in_force,
)
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.operations.sandbox import sandbox_info
from tai42_skeleton.sandbox.policy import resolve_sandbox_policy
from tai42_skeleton.sandbox.registry import SandboxHolder


class _FakeSandbox(ManagedSandbox):
    """A minimal provider over the shipped kit base: the holder/door tests never
    create a session, so the runtime primitives are stubs (an empty ledger on an
    in-process Redis drives ``list_sessions`` / ``reap``)."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        raise NotImplementedError

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        raise NotImplementedError

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        raise NotImplementedError

    async def _list_objects(self) -> list[ProviderObject]:
        return []

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        return []

    def dispatch_settings(self) -> SandboxDispatchSettings:
        return SandboxDispatchSettings()


# -- holder -------------------------------------------------------------------


def test_register_binds_the_resolved_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = SandboxPolicy(egress="internal", isolation="vm", scrub_transcript=True, durable=False)
    monkeypatch.setattr("tai42_skeleton.sandbox.registry.resolve_sandbox_policy", lambda: resolved)
    holder = SandboxHolder()
    holder.register_sandbox(_FakeSandbox)
    assert isinstance(holder.sandbox, _FakeSandbox)
    # The resolved policy the holder bound is the value the kit create chokepoint enforces.
    assert holder.sandbox._policy == resolved  # pyright: ignore[reportPrivateUsage]


def test_require_raises_naming_the_manifest_field() -> None:
    holder = SandboxHolder()
    with pytest.raises(SandboxUnavailableError) as excinfo:
        holder.require()
    assert "sandbox_module" in str(excinfo.value)


def test_require_returns_the_registered_provider() -> None:
    holder = SandboxHolder()
    holder.register_sandbox(_FakeSandbox)
    assert holder.require() is holder.sandbox


def test_same_provider_reregistration_is_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    # The importer's find_spec + submodule reload imports one provider module twice; the
    # reload re-executes the class body, so the second registration is a DISTINCT class
    # object that names the same provider (same module + qualname). It must be benign:
    # re-bind and leave exactly one bound provider of that provider.
    resolved = SandboxPolicy(egress="internal", isolation="vm", scrub_transcript=True, durable=False)
    monkeypatch.setattr("tai42_skeleton.sandbox.registry.resolve_sandbox_policy", lambda: resolved)

    # A distinct class OBJECT that mimics a reload of _FakeSandbox (same module + qualname).
    class reloaded(_FakeSandbox):
        pass

    reloaded.__qualname__ = _FakeSandbox.__qualname__
    reloaded.__module__ = _FakeSandbox.__module__
    assert reloaded is not _FakeSandbox
    holder = SandboxHolder()
    holder.register_sandbox(_FakeSandbox)
    first = holder.sandbox
    holder.register_sandbox(reloaded)
    assert isinstance(holder.sandbox, reloaded)
    assert holder.sandbox is not first
    assert holder.sandbox._policy == resolved  # pyright: ignore[reportPrivateUsage]


def test_different_class_registration_is_a_loud_conflict() -> None:
    class _OtherSandbox(_FakeSandbox):
        pass

    holder = SandboxHolder()
    holder.register_sandbox(_FakeSandbox)
    with pytest.raises(RuntimeError, match="already registered"):
        holder.register_sandbox(_OtherSandbox)


def test_register_rejects_a_non_managed_provider() -> None:
    class _NotManaged:
        pass

    holder = SandboxHolder()
    with pytest.raises(TypeError, match="ManagedSandbox"):
        holder.register_sandbox(_NotManaged)  # pyright: ignore[reportArgumentType]


# -- resolved policy ----------------------------------------------------------


def test_resolve_sandbox_policy_reads_the_four_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "none")
    monkeypatch.setenv("TAI_MCP_SANDBOX_ISOLATION", "vm")
    monkeypatch.setenv("TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT", "true")
    monkeypatch.setenv("TAI_MCP_SANDBOX_DURABLE", "false")
    policy = resolve_sandbox_policy()
    assert policy == SandboxPolicy(egress="none", isolation="vm", scrub_transcript=True, durable=False)


def test_resolved_policy_defaults_are_the_open_platform_posture(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "TAI_MCP_SANDBOX_EGRESS",
        "TAI_MCP_SANDBOX_ISOLATION",
        "TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT",
        "TAI_MCP_SANDBOX_DURABLE",
    ):
        monkeypatch.delenv(var, raising=False)
    policy = resolve_sandbox_policy()
    assert policy == SandboxPolicy(egress="egress", isolation="container", scrub_transcript=False, durable=True)


# -- facade accessor + identity door ------------------------------------------


@pytest.fixture
def bound_app(monkeypatch: pytest.MonkeyPatch, ledger_redis: object, process_app_with_empty_manifest: TaiMCP):
    app = process_app_with_empty_manifest
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", None)
    return app


def test_policy_accessor_callable_with_no_provider(bound_app) -> None:
    # The accessor reads operator config, so it resolves REGARDLESS of a provider.
    assert bound_app.sandboxes.sandbox is None
    assert isinstance(bound_app.sandboxes.sandbox_policy(), SandboxPolicy)


async def test_sandbox_info_present_false_shape_and_policy_present(bound_app) -> None:
    # The door never raises with no provider, and the resolved policy is present regardless.
    info = await sandbox_info()
    assert info["present"] is False
    assert info["provider"] is None
    assert info["module"] is None
    assert info["sessions"] == 0
    assert set(info["policy"]) == {"egress", "isolation", "scrub_transcript", "durable"}
    assert (info["tiers_enforced"], info["egress_allow_list"], info["prepared_environments"]) == ([], False, 0)


async def test_sandbox_info_policy_equals_the_accessor(bound_app) -> None:
    # Accessor == door: both read the ONE shared resolved policy.
    info = await sandbox_info()
    policy = bound_app.sandboxes.sandbox_policy()
    assert info["policy"] == {
        "egress": policy.egress,
        "isolation": policy.isolation,
        "scrub_transcript": policy.scrub_transcript,
        "durable": policy.durable,
    }


async def test_sandbox_info_present_true_when_registered(
    bound_app, open_reach: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", _FakeSandbox())
    info = await sandbox_info()
    assert info["present"] is True
    assert info["provider"] == "_FakeSandbox"
    assert info["module"] == _FakeSandbox.__module__
    assert info["sessions"] == 0
    assert info["tiers_enforced"] == []
    assert info["egress_allow_list"] is False
    assert info["prepared_environments"] == 0


class _Declaring(_FakeSandbox):
    async def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(tiers=frozenset({"egress", "none"}), egress_allow_list=True)

    async def list_prepared_environments(self) -> list[PreparedEnvironmentRef]:
        return [
            PreparedEnvironmentRef(cache_key="sha256:ab"),
            PreparedEnvironmentRef(cache_key="sha256:cd"),
        ]


async def test_sandbox_info_reports_the_tiers_in_order_and_counts_the_ready_environments(
    bound_app, open_reach: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", _Declaring())
    info = await sandbox_info()
    assert info["tiers_enforced"] == ["none", "egress"]
    assert info["prepared_environments"] == 2


async def test_sandbox_info_reports_the_allow_list_fact_in_force_not_the_setting(
    bound_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lookup_answering({}))
    sandbox = _Declaring()
    monkeypatch.setattr(bound_app._sandbox_holder, "_sandbox", sandbox)
    await apply_reach(sandbox, dict, tick=False)
    monkeypatch.setenv("TAI_SANDBOX_EGRESS_ALLOW", '["gone.example.com"]')
    reset_all_settings()
    assert (await sandbox_info())["egress_allow_list"] is False

    await apply_reach(sandbox, dict, tick=False)

    assert [entry.error is None for entry in reach_in_force().allow_list] == [False]
    assert (await sandbox_info())["egress_allow_list"] is True
