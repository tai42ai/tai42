"""The network rule: each tier's rule bodies, the reach policy's build entry by entry, and a session's way hosts."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from ipaddress import ip_network
from typing import Any, cast

import pytest

from tai42_kit.sandbox.network import (
    PRIVATE_RANGES,
    EngineHostsDeclarationError,
    NetfilterRule,
    PublicReach,
    ReachPolicy,
    build_reach_policy,
    declared_engine_hosts,
    read_engine_hosts,
    resolve_way_hosts,
    tier_rules,
)

_EVERYTHING = PublicReach(is_list=False, addresses=())


def _networks(*texts: str) -> tuple[Any, ...]:
    return tuple(ip_network(text) for text in texts)


def _lines(rules: list[NetfilterRule], version: int) -> list[str]:
    return [" ".join(rule.arguments) for rule in rules if rule.ip_version == version]


def _kind(hosts: list[str]) -> Callable[[], list[str]]:
    return lambda: hosts


async def _build(allow: list[str], kinds: dict[str, Callable[[], object]]) -> ReachPolicy:
    return await build_reach_policy(allow, read_engine_hosts(kinds), in_force=None)


# --- the tiers' rule bodies -------------------------------------------------


def test_the_private_ranges_are_the_seven() -> None:
    assert [str(network) for network in PRIVATE_RANGES] == [
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "fc00::/7",
        "fe80::/10",
    ]


def test_a_none_tier_accepts_the_resolvers_then_the_engine_hosts_and_drops() -> None:
    rules = tier_rules(
        "none",
        resolvers=["10.0.0.2", "fd00::2"],
        internal_cidrs=["10.5.0.0/16"],
        reach=None,
        engine_hosts=_networks("8.8.8.8/32", "2001:4860::8/128"),
    )
    assert _lines(rules, 4) == [
        "-d 10.0.0.2 -p udp --dport 53 -j ACCEPT",
        "-d 10.0.0.2 -p tcp --dport 53 -j ACCEPT",
        "-d 8.8.8.8/32 -j ACCEPT",
        "-j DROP",
    ]
    assert _lines(rules, 6) == [
        "-d fd00::2 -p udp --dport 53 -j ACCEPT",
        "-d fd00::2 -p tcp --dport 53 -j ACCEPT",
        "-d 2001:4860::8/128 -j ACCEPT",
        "-j DROP",
    ]


def test_an_internal_tier_accepts_the_deployments_cidrs_after_the_engine_hosts_and_drops() -> None:
    rules = tier_rules(
        "internal",
        resolvers=["10.0.0.2"],
        internal_cidrs=["10.5.0.0/16", "fd00:5::/64"],
        reach=None,
        engine_hosts=_networks("8.8.8.8/32"),
    )
    assert _lines(rules, 4) == [
        "-d 10.0.0.2 -p udp --dport 53 -j ACCEPT",
        "-d 10.0.0.2 -p tcp --dport 53 -j ACCEPT",
        "-d 8.8.8.8/32 -j ACCEPT",
        "-d 10.5.0.0/16 -j ACCEPT",
        "-j DROP",
    ]
    assert _lines(rules, 6) == ["-d fd00:5::/64 -j ACCEPT", "-j DROP"]


def test_an_internal_tier_with_no_cidrs_reaches_the_resolvers_and_the_engine_hosts_alone() -> None:
    rules = tier_rules(
        "internal", resolvers=["10.0.0.2"], internal_cidrs=[], reach=None, engine_hosts=_networks("8.8.8.8/32")
    )
    assert _lines(rules, 4) == [
        "-d 10.0.0.2 -p udp --dport 53 -j ACCEPT",
        "-d 10.0.0.2 -p tcp --dport 53 -j ACCEPT",
        "-d 8.8.8.8/32 -j ACCEPT",
        "-j DROP",
    ]
    assert _lines(rules, 6) == ["-j DROP"]


def test_an_egress_tier_with_no_list_drops_the_private_ranges_and_accepts_the_rest() -> None:
    rules = tier_rules(
        "egress",
        resolvers=["10.0.0.2"],
        internal_cidrs=["10.5.0.0/16"],
        reach=_EVERYTHING,
        engine_hosts=_networks("8.8.8.8/32"),
    )
    assert _lines(rules, 4) == [
        "-d 10.0.0.2 -p udp --dport 53 -j ACCEPT",
        "-d 10.0.0.2 -p tcp --dport 53 -j ACCEPT",
        "-d 8.8.8.8/32 -j ACCEPT",
        "-d 10.0.0.0/8 -j DROP",
        "-d 172.16.0.0/12 -j DROP",
        "-d 192.168.0.0/16 -j DROP",
        "-d 169.254.0.0/16 -j DROP",
        "-d 100.64.0.0/10 -j DROP",
        "-j ACCEPT",
    ]
    assert _lines(rules, 6) == ["-d fc00::/7 -j DROP", "-d fe80::/10 -j DROP", "-j ACCEPT"]


def test_an_egress_tier_with_a_list_accepts_the_lists_addresses_and_drops_the_rest() -> None:
    reach = PublicReach(is_list=True, addresses=_networks("1.1.1.0/24", "2606:4700::/32"))
    rules = tier_rules("egress", resolvers=[], internal_cidrs=[], reach=reach, engine_hosts=())
    assert _lines(rules, 4)[-2:] == ["-d 1.1.1.0/24 -j ACCEPT", "-j DROP"]
    assert _lines(rules, 6) == [
        "-d fc00::/7 -j DROP",
        "-d fe80::/10 -j DROP",
        "-d 2606:4700::/32 -j ACCEPT",
        "-j DROP",
    ]


def test_an_egress_tier_whose_list_has_no_built_entry_reaches_nothing_public() -> None:
    reach = PublicReach(is_list=True, addresses=())
    rules = tier_rules("egress", resolvers=[], internal_cidrs=[], reach=reach, engine_hosts=())
    for version in (4, 6):
        assert all(line.endswith("-j DROP") for line in _lines(rules, version))
        assert _lines(rules, version)[-1] == "-j DROP"


def test_a_reached_and_a_refused_destination_jump_to_the_targets_given() -> None:
    rules = tier_rules(
        "egress",
        resolvers=["10.0.0.2"],
        internal_cidrs=[],
        reach=PublicReach(is_list=True, addresses=_networks("1.1.1.0/24")),
        engine_hosts=_networks("8.8.8.8/32"),
        reached_target="RETURN",
        refused_target="REFUSED",
    )
    assert _lines(rules, 4) == [
        "-d 10.0.0.2 -p udp --dport 53 -j RETURN",
        "-d 10.0.0.2 -p tcp --dport 53 -j RETURN",
        "-d 8.8.8.8/32 -j RETURN",
        "-d 10.0.0.0/8 -j REFUSED",
        "-d 172.16.0.0/12 -j REFUSED",
        "-d 192.168.0.0/16 -j REFUSED",
        "-d 169.254.0.0/16 -j REFUSED",
        "-d 100.64.0.0/10 -j REFUSED",
        "-d 1.1.1.0/24 -j RETURN",
        "-j REFUSED",
    ]


def test_an_egress_tier_with_no_reach_given_is_an_error() -> None:
    with pytest.raises(ValueError, match="egress tier's rules need the public reach"):
        tier_rules("egress", resolvers=[], internal_cidrs=[], reach=None, engine_hosts=())


def test_a_tier_the_contract_does_not_know_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown network tier 'open'"):
        tier_rules(cast(Any, "open"), resolvers=[], internal_cidrs=[], reach=None, engine_hosts=())


def test_a_malformed_resolver_or_cidr_is_an_error() -> None:
    with pytest.raises(ValueError, match="'resolver'"):
        tier_rules("none", resolvers=["resolver"], internal_cidrs=[], reach=None, engine_hosts=())
    with pytest.raises(ValueError, match="'network'"):
        tier_rules("internal", resolvers=[], internal_cidrs=["network"], reach=None, engine_hosts=())


# --- the reach policy's build: the allow-list -------------------------------


async def test_an_empty_allow_list_is_everything_public() -> None:
    policy = await _build([], {})
    assert policy.public_reach == _EVERYTHING
    assert policy.engine_host_addresses == ()
    assert policy == ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())


async def test_the_allow_lists_cidrs_and_every_address_of_its_names_are_the_public_reach(
    names: dict[str, list[str]],
) -> None:
    names["api.example.com"] = ["93.184.216.34", "2606:2800::1", "93.184.216.34"]
    policy = await _build(["1.1.1.0/24", "api.example.com", "9.9.9.9"], {})
    assert policy.public_reach == PublicReach(
        is_list=True, addresses=_networks("1.1.1.0/24", "93.184.216.34/32", "2606:2800::1/128", "9.9.9.9/32")
    )
    assert [(entry.name, entry.error) for entry in policy.allow_list] == [
        ("1.1.1.0/24", None),
        ("api.example.com", None),
        ("9.9.9.9", None),
    ]


async def test_a_name_whose_answers_come_back_in_another_order_builds_an_equal_reach(
    names: dict[str, list[str]],
) -> None:
    names["api.example.com"] = ["93.184.216.34", "2606:2800::1", "93.184.216.35"]
    first = await _build(["api.example.com"], {"one": _kind(["api.example.com"])})
    names["api.example.com"] = ["2606:2800::1", "93.184.216.35", "93.184.216.34"]
    second = await _build(["api.example.com"], {"one": _kind(["api.example.com"])})
    assert first == second


async def test_a_name_with_several_private_answers_names_the_same_one_in_any_order(
    names: dict[str, list[str]],
) -> None:
    names["inner.example.com"] = ["10.0.0.9", "10.0.0.7"]
    first = await _build(["inner.example.com"], {})
    names["inner.example.com"] = ["10.0.0.7", "10.0.0.9"]
    second = await _build(["inner.example.com"], {})
    assert first == second


async def test_an_allow_list_name_that_does_not_resolve_is_left_out_with_its_error(names: dict[str, list[str]]) -> None:
    names["api.example.com"] = ["93.184.216.34"]
    policy = await _build(["gone.example.com", "api.example.com"], {})
    gone = policy.allow_list[0]
    assert gone.error == "TAI_SANDBOX_EGRESS_ALLOW: gone.example.com does not resolve"
    assert gone.addresses == ()
    assert policy.public_reach.addresses == _networks("93.184.216.34/32")


async def test_a_list_none_of_whose_entries_built_is_never_everything_public(names: dict[str, list[str]]) -> None:
    policy = await _build(["gone.example.com"], {})
    assert policy.public_reach == PublicReach(is_list=True, addresses=())


@pytest.mark.parametrize(
    "entry",
    [
        "10.1.0.0/16",
        "10.0.0.0/8",
        "0.0.0.0/0",
        "::/0",
        "fd00::/8",
        "169.254.169.254",
        "100.100.7.0/24",
        "::ffff:10.0.0.1",
    ],
)
async def test_an_allow_list_cidr_that_overlaps_a_private_range_is_left_out(entry: str) -> None:
    policy = await _build([entry], {})
    assert policy.allow_list[0].error == (
        f"TAI_SANDBOX_EGRESS_ALLOW: {entry} overlaps a private range; the egress tier never reaches one"
    )
    assert policy.public_reach == PublicReach(is_list=True, addresses=())


async def test_a_name_with_one_private_address_is_left_out_whole(names: dict[str, list[str]]) -> None:
    names["mixed.example.com"] = ["93.184.216.34", "10.0.0.7"]
    policy = await _build(["mixed.example.com"], {"one": _kind(["mixed.example.com"])})
    assert [entry.error for entry in (*policy.allow_list, *policy.engine_hosts)] == [
        "TAI_SANDBOX_EGRESS_ALLOW: mixed.example.com resolves to 10.0.0.7, a private address",
        "engine hosts: mixed.example.com resolves to 10.0.0.7, a private address",
    ]
    assert policy.public_reach.addresses == ()
    assert policy.engine_host_addresses == ()


# --- the reach policy's build: the kinds' engine hosts ----------------------


async def test_the_engine_hosts_are_the_kinds_distinct_names_in_a_set_of_their_own(names: dict[str, list[str]]) -> None:
    names["engine.example.com"] = ["93.184.216.34"]
    names["other.example.com"] = ["2606:2800::1"]
    policy = await _build(
        [],
        {
            "one": _kind(["engine.example.com"]),
            "two": _kind(["engine.example.com", "other.example.com"]),
            "three": _kind([]),
        },
    )
    assert [entry.name for entry in policy.engine_hosts] == ["engine.example.com", "other.example.com"]
    assert policy.engine_host_addresses == _networks("93.184.216.34/32", "2606:2800::1/128")
    assert policy.public_reach == _EVERYTHING


async def test_an_engine_host_that_does_not_resolve_leaves_the_others_built(names: dict[str, list[str]]) -> None:
    names["engine.example.com"] = ["93.184.216.34"]
    policy = await _build([], {"one": _kind(["gone.example.com", "engine.example.com"])})
    assert [entry.error for entry in policy.engine_hosts] == ["engine hosts: gone.example.com does not resolve", None]
    assert policy.engine_host_addresses == _networks("93.184.216.34/32")


@pytest.mark.parametrize("host", ["", "a..b", "x" * 64 + ".example.com", "not a host"])
@pytest.mark.usefixtures("names")
async def test_a_string_that_is_no_host_name_is_a_name_that_does_not_resolve(host: str) -> None:
    policy = await _build([host], {"one": _kind([host])})
    assert [entry.error for entry in (*policy.allow_list, *policy.engine_hosts)] == [
        f"TAI_SANDBOX_EGRESS_ALLOW: {host} does not resolve",
        f"engine hosts: {host} does not resolve",
    ]
    (way_host,) = await resolve_way_hosts([host])
    assert way_host.error == f"way hosts: {host} does not resolve"


async def test_a_lookup_that_answers_no_address_is_a_name_that_does_not_resolve(names: dict[str, list[str]]) -> None:
    names["empty.example.com"] = []
    policy = await _build([], {"one": _kind(["empty.example.com"])})
    assert policy.engine_hosts[0].error == "engine hosts: empty.example.com does not resolve"


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        (None, "None"),
        ("engine.example.com", "'engine.example.com'"),
        (("engine.example.com",), "('engine.example.com',)"),
        (["engine.example.com", 7], "['engine.example.com', 7]"),
    ],
)
async def test_a_kind_that_answers_no_list_of_strings_is_one_entry_of_its_own(
    names: dict[str, list[str]], answer: Any, shown: str
) -> None:
    names["other.example.com"] = ["93.184.216.34"]
    policy = await _build([], {"broken": lambda: answer, "other": _kind(["other.example.com"])})
    (unread,) = policy.unread_kinds
    assert unread.name == "agent kind broken"
    assert unread.error == f"agent kind broken declares no valid engine hosts: {shown}"
    assert unread.addresses == ()
    assert [entry.name for entry in policy.engine_hosts] == ["other.example.com"]


async def test_a_kind_whose_declaration_raises_is_one_entry_with_the_raises_text() -> None:
    def declaration() -> list[str]:
        raise RuntimeError("no region is set")

    policy = await _build([], {"broken": declaration})
    assert [entry.error for entry in policy.unread_kinds] == [
        "agent kind broken declares no valid engine hosts: no region is set"
    ]


def test_a_declaration_that_raises_is_refused_naming_the_kind_its_raise_the_cause() -> None:
    raised_by_kind = RuntimeError("no region is set")

    def declaration() -> list[str]:
        raise raised_by_kind

    with pytest.raises(EngineHostsDeclarationError) as raised:
        declared_engine_hosts("broken", declaration)
    assert str(raised.value) == "agent kind broken declares no valid engine hosts: no region is set"
    assert raised.value.__cause__ is raised_by_kind


def test_a_cancellation_out_of_a_declaration_ends_the_read() -> None:
    def declaration() -> list[str]:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        read_engine_hosts({"broken": declaration})


def test_every_declaration_is_called_once_a_read() -> None:
    calls: list[str] = []

    def declaration() -> list[str]:
        calls.append("read")
        return ["engine.example.com"]

    assert read_engine_hosts({"one": declaration}) == {"one": ("engine.example.com",)}
    assert calls == ["read"]


async def test_a_lookup_failure_that_is_no_answer_about_the_name_ends_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        raise MemoryError

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(MemoryError):
        await _build(["api.example.com"], {})


# --- the addresses a name is judged on --------------------------------------


async def test_a_mapped_address_is_its_ipv4_address(names: dict[str, list[str]]) -> None:
    names["mapped.example.com"] = ["::ffff:93.184.216.34"]
    names["hidden.example.com"] = ["::ffff:10.0.0.7"]
    policy = await _build([], {"one": _kind(["mapped.example.com", "hidden.example.com"])})
    assert policy.engine_host_addresses == _networks("93.184.216.34/32")
    assert policy.engine_hosts[1].error == (
        "engine hosts: hidden.example.com resolves to ::ffff:10.0.0.7, a private address"
    )


async def test_a_scoped_link_local_address_is_private(names: dict[str, list[str]]) -> None:
    names["near.example.com"] = ["fe80::1%eth0"]
    policy = await _build([], {"one": _kind(["near.example.com"])})
    assert policy.engine_hosts[0].error == (
        "engine hosts: near.example.com resolves to fe80::1%eth0, a private address"
    )


# --- a session's way hosts --------------------------------------------------


async def test_way_hosts_are_resolved_to_every_address(names: dict[str, list[str]]) -> None:
    names["signin.example.com"] = ["93.184.216.34", "2606:2800::1"]
    (entry,) = await resolve_way_hosts(["signin.example.com", "signin.example.com"])
    assert entry.error is None
    assert entry.addresses == _networks("93.184.216.34/32", "2606:2800::1/128")


async def test_a_way_host_whose_lookup_fails_for_the_moment_names_the_failed_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    [entry] = await resolve_way_hosts(["signin.example.com"])
    assert entry.addresses == ()
    assert entry.error == (
        "way hosts: the lookup of signin.example.com failed: [Errno -3] Temporary failure in name resolution"
    )


async def test_a_way_host_that_does_not_build_names_itself(names: dict[str, list[str]]) -> None:
    names["inner.example.com"] = ["192.168.1.4"]
    entries = await resolve_way_hosts(["gone.example.com", "inner.example.com"])
    assert [entry.error for entry in entries] == [
        "way hosts: gone.example.com does not resolve",
        "way hosts: inner.example.com resolves to 192.168.1.4, a private address",
    ]
    assert [entry.addresses for entry in entries] == [(), ()]
