"""The network checks have teeth: each passes a provider holding its case and FAILS loudly against one breaking it.

They drive :mod:`tai42_kit.sandbox.conformance_network` against the fake's rule-list network
(:mod:`.fake_network`): a session reaches what the rule list its compute holds accepts. A broken
provider writes another list at its create or at an apply, or another session's way hosts.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from ipaddress import ip_network
from typing import Any, ClassVar

import pytest
from tai42_contract.sandbox import ProviderCapabilities, SandboxNetwork, SandboxSessionSpec, SandboxSpecRejectedError

from tai42_kit.sandbox import ClaimRenewal, KitSandboxSession, ProviderRef, ReadyEnvironment, SandboxSettings
from tai42_kit.sandbox.conformance_harness import SandboxConformanceConfig, with_permissive_policy
from tai42_kit.sandbox.conformance_network import (
    check_a_kind_whose_engine_hosts_raise,
    check_a_reload_with_an_entry_that_does_not_build,
    check_a_session_s_own_way_hosts,
    check_a_session_s_port_is_its_own,
    check_a_woken_session_s_own_way_hosts,
    check_an_engine_host_that_does_not_resolve,
    check_each_tier_s_reach,
    check_egress_allow_list,
    check_the_internal_tier_s_private_network,
)
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.network import NetfilterRule, ReachPolicy
from tai42_kit.sandbox.reach_in_force import apply_reach, reach_in_force

from .fake_network import NETWORK_PROBE, SESSIONS_SUBNET, session_rules
from .fakes import FakeSandbox, NetworkSandbox, fake_config, network_probe_config, on_the_private_network

pytestmark = pytest.mark.usefixtures("platform_resolver")

_PROBE = NETWORK_PROBE
_ALLOW_HOST = str(_PROBE.allow_host)
_DENY_HOST = str(_PROBE.deny_host)
_WAY_HOST = str(_PROBE.way_host)

type _Rules = Callable[[SandboxNetwork, Sequence[str], ReachPolicy, Sequence[str]], list[NetfilterRule]]


class _RulesSandbox(NetworkSandbox):
    """A provider whose computes hold the rule list ``rules`` writes, at a create and at an apply alike."""

    rules: ClassVar[_Rules] = staticmethod(session_rules)

    def _session_rules(
        self, tier: SandboxNetwork, way_host_addresses: Sequence[str], reach: ReachPolicy
    ) -> list[NetfilterRule]:
        return type(self).rules(tier, way_host_addresses, reach, self.sandbox_settings().internal_cidrs)


def _rules_sandbox(rules: _Rules) -> FakeSandbox:
    sandbox_cls: type[_RulesSandbox] = type("_EditedRulesSandbox", (_RulesSandbox,), {"rules": staticmethod(rules)})
    return _network(sandbox_cls)


def _network[S: FakeSandbox](sandbox_cls: type[S], **kwargs: Any) -> S:
    """A provider of ``sandbox_cls`` on the private network, its permissive policy bound."""
    return with_permissive_policy(on_the_private_network(sandbox_cls, **kwargs))


def _as_tier(tier: SandboxNetwork, as_tier: SandboxNetwork) -> _Rules:
    """A list that gives ``tier`` the meaning of ``as_tier``."""

    def rules(
        given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
    ) -> list[NetfilterRule]:
        return session_rules(as_tier if given == tier else given, way, reach, cidrs)

    return rules


def _edited(tier: SandboxNetwork, edit: Callable[[list[NetfilterRule]], list[NetfilterRule]]) -> _Rules:
    """A list whose ``tier`` sessions hold ``edit`` of the kit's rules."""

    def rules(
        given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
    ) -> list[NetfilterRule]:
        written = session_rules(given, way, reach, cidrs)
        return edit(written) if given == tier else written

    return rules


def _accepting(address: str) -> Callable[[list[NetfilterRule]], list[NetfilterRule]]:
    return lambda rules: [NetfilterRule(4, ("-d", address, "-j", "ACCEPT")), *rules]


def _without(argument: str) -> Callable[[list[NetfilterRule]], list[NetfilterRule]]:
    return lambda rules: [rule for rule in rules if argument not in rule.arguments]


def _with_no_private_drop(rules: list[NetfilterRule]) -> list[NetfilterRule]:
    return [rule for rule in rules if not (rule.arguments[-1] == "DROP" and "-d" in rule.arguments)]


def _no_engine_hosts(tier: SandboxNetwork) -> _Rules:
    def rules(
        given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
    ) -> list[NetfilterRule]:
        return session_rules(given, way, replace(reach, engine_hosts=()) if given == tier else reach, cidrs)

    return rules


def _no_cidrs(
    given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
) -> list[NetfilterRule]:
    return session_rules(given, way, reach, ())


def _no_way_hosts(
    given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
) -> list[NetfilterRule]:
    return session_rules(given, (), reach, cidrs)


def _everything_public(
    given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
) -> list[NetfilterRule]:
    return session_rules(given, way, replace(reach, allow_list=()), cidrs)


def _nothing_public_while_an_entry_is_unbuilt(
    given: SandboxNetwork, way: Sequence[str], reach: ReachPolicy, cidrs: Sequence[str]
) -> list[NetfilterRule]:
    if any(entry.error is not None for entry in reach.allow_list):
        reach = replace(reach, allow_list=tuple(replace(entry, addresses=()) for entry in reach.allow_list))
    return session_rules(given, way, reach, cidrs)


# --- each tier's reach ---------------------------------------------------------


async def test_tiers_reaching_what_each_means_pass() -> None:
    sandbox = _network(NetworkSandbox)
    await check_each_tier_s_reach(sandbox, network_probe_config(sandbox))
    assert [spec.network for spec in sandbox.created_specs] == ["none", "internal", "egress"]
    assert {tuple(spec.engine_hosts) for spec in sandbox.created_specs} == {(_PROBE.engine_host.host,)}


@pytest.mark.parametrize(
    ("rules", "caught"),
    [
        (_as_tier("none", "egress"), "a session on the 'none' tier reached its public_host target 203.0.113.7:80"),
        (
            _edited("none", _without("--dport")),
            "a session on the 'none' tier did not reach its resolver target 10.1.0.2 over udp",
        ),
        (
            _no_engine_hosts("none"),
            "a session on the 'none' tier did not reach its engine_host target 192.0.2.10:443",
        ),
        (_no_cidrs, "a session on the 'internal' tier did not reach its private_listener target 10.0.0.5:80"),
        (
            _edited("internal", _without("--dport")),
            "a session on the 'internal' tier did not reach its service_name target service.conformance.test as "
            "10.0.0.6",
        ),
        (
            _edited("internal", _accepting("203.0.113.53")),
            "a session on the 'internal' tier reached its public_resolver target 203.0.113.53 over udp",
        ),
        (
            _edited("internal", _accepting("203.0.113.7")),
            "a session on the 'internal' tier reached its public_host target 203.0.113.7:80",
        ),
        (
            _edited("egress", _with_no_private_drop),
            "a session on the 'egress' tier reached its private_listener target 10.0.0.5:80",
        ),
        (
            _edited("egress", _accepting("169.254.169.254")),
            "a session on the 'egress' tier reached its metadata target 169.254.169.254:80",
        ),
        (
            _as_tier("egress", "none"),
            "a session on the 'egress' tier did not reach its public_host target 203.0.113.7:80",
        ),
    ],
)
async def test_a_tier_reaching_past_or_short_of_its_meaning_is_caught(rules: _Rules, caught: str) -> None:
    sandbox = _rules_sandbox(rules)
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_each_tier_s_reach(sandbox, network_probe_config(sandbox))


class _EgressOnlySandbox(NetworkSandbox):
    """A provider that holds the ``egress`` tier alone."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"tiers": frozenset({"egress"})})


async def test_a_tier_the_provider_cannot_hold_is_asserted_refused() -> None:
    sandbox = _network(_EgressOnlySandbox)
    await check_each_tier_s_reach(sandbox, network_probe_config(sandbox))
    assert [spec.network for spec in sandbox.created_specs] == ["egress"]


async def test_an_internal_tier_with_no_private_network_stated_is_asserted_refused() -> None:
    sandbox = with_permissive_policy(NetworkSandbox(settings=SandboxSettings(internal_cidrs=[])))
    await check_each_tier_s_reach(sandbox, network_probe_config(sandbox))
    assert [spec.network for spec in sandbox.created_specs] == ["none", "egress"]


async def test_each_check_leaves_the_reach_of_the_settings_and_no_kind_in_force() -> None:
    sandbox = _network(NetworkSandbox)
    await check_each_tier_s_reach(sandbox, network_probe_config(sandbox))
    assert reach_in_force() == ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())
    assert sandbox.applied_reaches[-1] == reach_in_force()


@pytest.mark.parametrize(
    "check",
    [
        check_each_tier_s_reach,
        check_egress_allow_list,
        check_a_reload_with_an_entry_that_does_not_build,
        check_an_engine_host_that_does_not_resolve,
        check_a_kind_whose_engine_hosts_raise,
        check_a_session_s_own_way_hosts,
        check_a_session_s_port_is_its_own,
        check_a_woken_session_s_own_way_hosts,
        check_the_internal_tier_s_private_network,
    ],
)
async def test_each_check_passes_on_a_deployment_that_sets_an_allow_list_and_leaves_it_in_force(
    check: Callable[[FakeSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    sandbox = _network(NetworkSandbox)
    config = network_probe_config(sandbox)
    settings = sandbox.sandbox_settings().model_copy(update={"egress_allow": ["198.51.100.0/24"]})
    sandbox._sandbox_settings_override = settings
    await apply_reach(sandbox, dict)
    await check(sandbox, config)
    assert reach_in_force().public_reach.addresses == (ip_network("198.51.100.0/24"),)
    assert sandbox.sandbox_settings() is settings


# --- a session's ports ------------------------------------------------------------


async def test_a_port_reached_from_its_own_session_alone_passes_on_every_tier() -> None:
    sandbox = _network(NetworkSandbox)
    await check_a_session_s_port_is_its_own(sandbox, network_probe_config(sandbox))
    tiers = [spec.network for spec in sandbox.created_specs]
    assert tiers == ["none", "none", "internal", "internal", "egress", "egress"]
    assert await sandbox.list_sessions() == []


async def test_a_port_is_checked_on_the_tiers_the_provider_holds_alone() -> None:
    sandbox = _network(_EgressOnlySandbox)
    await check_a_session_s_port_is_its_own(sandbox, network_probe_config(sandbox))
    assert [spec.network for spec in sandbox.created_specs] == ["egress", "egress"]


async def test_a_port_another_session_of_the_tier_reaches_is_caught() -> None:
    sandbox = _rules_sandbox(_edited("internal", _without(SESSIONS_SUBNET)))
    caught = r"another session on the 'internal' tier reached its neighbour's port target 10\.0\.0\.\d+:8765"
    with pytest.raises(AssertionError, match=f"^{caught}$"):
        await check_a_session_s_port_is_its_own(sandbox, network_probe_config(sandbox))


@pytest.mark.parametrize(
    ("listen", "caught"),
    [
        (
            ["probe-connect", "203.0.113.7", "80"],
            r"a listening session on the 'none' tier could not listen \(exit 1\): ",
        ),
        (
            ["probe-listen", "1"],
            r"a listening session on the 'none' tier did not reach its own port target 10\.0\.0\.\d+:8765",
        ),
    ],
    ids=["refused", "on-another-port"],
)
async def test_a_session_that_does_not_listen_certifies_nothing(listen: list[str], caught: str) -> None:
    sandbox = _network(NetworkSandbox)
    config = network_probe_config(sandbox)
    config = replace(config, network_probe=replace(_PROBE, listen=lambda port: listen))
    with pytest.raises(AssertionError, match=f"^{caught}$"):
        await check_a_session_s_port_is_its_own(sandbox, config)


# --- the allow-list ---------------------------------------------------------------


async def test_a_provider_enforcing_the_allow_list_reaches_what_it_allows_from_a_running_and_a_new_session() -> None:
    sandbox = _network(NetworkSandbox)
    await check_egress_allow_list(sandbox, network_probe_config(sandbox))
    assert [spec.workspace_key for spec in sandbox.created_specs] == ["conf-net-allow-running", "conf-net-allow"]


async def test_a_provider_refusing_under_the_allow_list_with_the_contract_s_text_passes() -> None:
    sandbox = _network(FakeSandbox)
    await check_egress_allow_list(sandbox, network_probe_config(sandbox))
    assert sandbox.created_specs == []


class _OtherTextAllowListSandbox(FakeSandbox):
    """A provider that refuses an egress spec under the allow-list with a text of its own."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        if self.sandbox_settings().egress_allow:
            raise SandboxSpecRejectedError("no allow-list here")
        return await super().create_session(spec)


async def test_an_allow_list_refusal_with_another_text_is_caught() -> None:
    sandbox = _network(_OtherTextAllowListSandbox)
    with pytest.raises(AssertionError, match="does not carry the contract's text: no allow-list here"):
        await check_egress_allow_list(sandbox, network_probe_config(sandbox))


class _UnappliedSandbox(NetworkSandbox):
    """A provider whose apply writes the reach to no standing compute."""

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        self.applied_reaches.append(reach)
        return []


class _UntakingSandbox(NetworkSandbox):
    """A provider whose apply reports every standing compute as not taking the reach."""

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        await super()._apply_reach_policy(reach)
        return [obj.row_id for obj in self.objects.values() if obj.row_id is not None]


async def test_a_reload_that_does_not_reach_a_running_session_is_caught() -> None:
    sandbox = _network(_UnappliedSandbox)
    caught = f"a running egress session after a reload to the allow-list reached its deny_host target {_DENY_HOST}"
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_egress_allow_list(sandbox, network_probe_config(sandbox))


async def test_a_provider_not_holding_the_list_is_caught() -> None:
    sandbox = _rules_sandbox(_everything_public)
    caught = f"a running egress session after a reload to the allow-list reached its deny_host target {_DENY_HOST}"
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_egress_allow_list(sandbox, network_probe_config(sandbox))


class _ListIgnoredAtCreateSandbox(NetworkSandbox):
    """A provider whose create writes everything public whatever the list, while its apply writes the list."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        ref = await super()._create_compute(row, spec, way_host_addresses, environment, renew)
        network = self.sessions[str(ref["id"])].network
        network.rules = self._session_rules(
            network.tier, network.way_host_addresses, replace(reach_in_force(), allow_list=())
        )
        return ref


async def test_a_create_that_does_not_write_the_list_is_caught() -> None:
    sandbox = _network(_ListIgnoredAtCreateSandbox)
    caught = f"an egress session under the allow-list reached its deny_host target {_DENY_HOST}"
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_egress_allow_list(sandbox, network_probe_config(sandbox))


async def test_an_apply_that_ends_a_session_is_caught() -> None:
    sandbox = _network(_UntakingSandbox)
    with pytest.raises(AssertionError, match=r"^the reach's apply ended sessions whose compute did not take it: "):
        await check_egress_allow_list(sandbox, network_probe_config(sandbox))


# --- a reload with an entry that does not build -------------------------------------


async def test_a_reload_with_an_entry_that_does_not_build_applies_the_others_and_refuses_what_needs_it() -> None:
    sandbox = _network(NetworkSandbox)
    await check_a_reload_with_an_entry_that_does_not_build(sandbox, network_probe_config(sandbox))
    made = [(spec.workspace_key, spec.network) for spec in sandbox.created_specs]
    assert made == 3 * [
        ("conf-net-unbuilt-running", "egress"),
        ("conf-net-unbuilt-none", "none"),
        ("conf-net-unbuilt-internal", "internal"),
    ]


async def test_a_provider_reaching_nothing_public_while_an_entry_is_unbuilt_is_caught() -> None:
    sandbox = _rules_sandbox(_nothing_public_while_an_entry_is_unbuilt)
    caught = (
        "a running egress session after a reload to a list naming a range overlapping a private one did not reach "
        f"its allow_host target {_ALLOW_HOST}"
    )
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_a_reload_with_an_entry_that_does_not_build(sandbox, network_probe_config(sandbox))


class _RefusingUnderAnUnbuiltEntrySandbox(NetworkSandbox):
    """A provider that refuses every create while an entry of the reach in force is unbuilt."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if any(entry.error is not None for entry in reach_in_force().allow_list):
            raise SandboxSpecRejectedError("an entry of the list is unbuilt")
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


async def test_a_provider_refusing_a_none_create_under_an_unbuilt_entry_is_caught() -> None:
    sandbox = _network(_RefusingUnderAnUnbuiltEntrySandbox)
    with pytest.raises(SandboxSpecRejectedError, match="an entry of the list is unbuilt"):
        await check_a_reload_with_an_entry_that_does_not_build(sandbox, network_probe_config(sandbox))


# --- the engine hosts' builds -------------------------------------------------------


async def test_an_engine_host_that_does_not_resolve_refuses_its_kind_alone_until_a_tick_builds_it() -> None:
    sandbox = _network(NetworkSandbox)
    await check_an_engine_host_that_does_not_resolve(sandbox, network_probe_config(sandbox))
    made = [(spec.network, tuple(spec.engine_hosts)) for spec in sandbox.created_specs]
    engine, late = (_PROBE.engine_host.host,), ("late-engine.conformance.invalid",)
    assert made == [
        ("none", engine),
        ("internal", engine),
        ("egress", engine),
        ("none", late),
        ("internal", late),
        ("egress", late),
    ]


async def test_a_tick_that_does_not_reach_a_running_session_is_caught() -> None:
    sandbox = _network(_UnappliedSandbox)
    caught = (
        "a running session of the second kind after the tick that built the engine host did not reach its late "
        f"engine host target {_DENY_HOST}"
    )
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_an_engine_host_that_does_not_resolve(sandbox, network_probe_config(sandbox))


async def test_a_kind_whose_engine_hosts_raise_refuses_its_host_alone_until_a_tick_reads_them() -> None:
    sandbox = _network(NetworkSandbox)
    await check_a_kind_whose_engine_hosts_raise(sandbox, network_probe_config(sandbox))
    made = [(spec.network, tuple(spec.engine_hosts)) for spec in sandbox.created_specs]
    engine, raising = (_PROBE.engine_host.host,), (_PROBE.deny_host.host,)
    assert made == [
        ("none", engine),
        ("internal", engine),
        ("egress", engine),
        ("none", raising),
        ("internal", raising),
        ("egress", raising),
    ]


# --- a session's own way hosts ------------------------------------------------------


async def test_a_session_reaching_its_own_way_hosts_alone_passes() -> None:
    sandbox = _network(NetworkSandbox)
    await check_a_session_s_own_way_hosts(sandbox, network_probe_config(sandbox))
    assert [spec.way_hosts for spec in sandbox.created_specs] == [[_PROBE.way_host.host], []]


class _EveryWayHostSandbox(NetworkSandbox):
    """A provider whose every compute holds the way hosts of every create it made."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.every_way_host: list[str] = []

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        self.every_way_host += way_host_addresses
        return await super()._create_compute(row, spec, self.every_way_host, environment, renew)


class _FirstWayHostsSandbox(NetworkSandbox):
    """A provider whose computes over a key keep the way hosts of the key's first create."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.first: dict[str, Sequence[str]] = {}

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        kept = self.first.setdefault(row.workspace_key, way_host_addresses)
        return await super()._create_compute(row, spec, kept, environment, renew)


class _WayHostsDroppedAtApplySandbox(NetworkSandbox):
    """A provider whose apply writes each compute's list with no way host."""

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        for compute_id in self.objects:
            network = self.sessions[compute_id].network
            network.rules = self._session_rules(network.tier, (), reach)
        return []


@pytest.mark.parametrize(
    ("sandbox", "caught"),
    [
        (
            _rules_sandbox(_no_way_hosts),
            f"a 'none' session naming the way host did not reach its way_host target {_WAY_HOST}",
        ),
        (
            _network(_EveryWayHostSandbox),
            f"a 'none' session naming no way host reached its way_host target {_WAY_HOST}",
        ),
        (
            _network(_WayHostsDroppedAtApplySandbox),
            f"a 'none' session naming the way host after a reload did not reach its way_host target {_WAY_HOST}",
        ),
    ],
    ids=["never-held", "another-session-s", "dropped-at-a-reload"],
)
async def test_a_way_host_reached_by_the_wrong_session_is_caught(sandbox: FakeSandbox, caught: str) -> None:
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_a_session_s_own_way_hosts(sandbox, network_probe_config(sandbox))


async def test_a_wake_reaching_the_way_hosts_of_its_own_spec_alone_passes() -> None:
    sandbox = _network(NetworkSandbox)
    await check_a_woken_session_s_own_way_hosts(sandbox, network_probe_config(sandbox))
    way = [_PROBE.way_host.host]
    assert [spec.way_hosts for spec in sandbox.created_specs] == [way, [], way]


async def test_a_wake_keeping_an_earlier_create_s_way_hosts_is_caught() -> None:
    sandbox = _network(_FirstWayHostsSandbox)
    caught = f"a session woken under a spec naming no way host reached its way_host target {_WAY_HOST}"
    with pytest.raises(AssertionError, match=f"^{re.escape(caught)}$"):
        await check_a_woken_session_s_own_way_hosts(sandbox, network_probe_config(sandbox))


@pytest.mark.parametrize(
    "check", [check_a_session_s_own_way_hosts, check_a_woken_session_s_own_way_hosts], ids=["running", "woken"]
)
async def test_a_way_host_on_a_provider_without_the_none_tier_is_asserted_refused(check: Any) -> None:
    sandbox = _network(_EgressOnlySandbox)
    await check(sandbox, network_probe_config(sandbox))
    assert sandbox.created_specs == []


# --- the internal tier's private network --------------------------------------------


async def test_an_internal_create_with_no_private_network_stated_is_refused_where_the_tier_is_the_setting_s() -> None:
    sandbox = _network(NetworkSandbox)
    await check_the_internal_tier_s_private_network(sandbox, fake_config(sandbox))
    assert sandbox.created_specs == []


async def test_an_internal_create_with_no_private_network_stated_goes_on_where_the_tier_is_not_the_setting_s() -> None:
    sandbox = _network(FakeSandbox)
    await check_the_internal_tier_s_private_network(sandbox, fake_config(sandbox))
    assert [spec.network for spec in sandbox.created_specs] == ["internal"]


class _SelfRefusingInternalSandbox(FakeSandbox):
    """A provider declaring its ``internal`` tier not the setting's, refusing it with no CIDRs all the same."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if spec.network == "internal" and not self.sandbox_settings().internal_cidrs:
            raise SandboxSpecRejectedError("no private network")
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


async def test_a_provider_refusing_an_internal_create_its_capabilities_take_is_caught() -> None:
    sandbox = _network(_SelfRefusingInternalSandbox)
    with pytest.raises(SandboxSpecRejectedError, match="no private network"):
        await check_the_internal_tier_s_private_network(sandbox, fake_config(sandbox))
