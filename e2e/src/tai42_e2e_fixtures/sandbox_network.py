"""The fake sandbox provider's network: each session's rule list, as its compute record holds it, and its walk.

A host process is never confined, so the list is a record of what the kit handed the provider, never
an enforcement: its own loopback accept first, then an accept per way-host address the create
resolved, then the kit's rule bodies of the session's tier. A probe run inside the session walks it as
netfilter would, first match wins, a packet no rule matches passing.
"""

from __future__ import annotations

from collections.abc import Sequence
from ipaddress import ip_address, ip_network
from pathlib import Path

from pydantic import JsonValue
from tai42_contract.sandbox import SandboxNetwork
from tai42_kit.sandbox import NetfilterRule, ReachPolicy, tier_rules

RULES_FIELD = "network_rules"

_RESOLV_CONF = Path("/etc/resolv.conf")

# The matches and verdicts of the kit's rule bodies, the only ones the walk reads.
_READ_OPTIONS = frozenset({"-d", "-p", "--dport", "-j"})
_VERDICTS = frozenset({"ACCEPT", "DROP"})

_LOOPBACK = (
    NetfilterRule(4, ("-d", "127.0.0.0/8", "-j", "ACCEPT")),
    NetfilterRule(6, ("-d", "::1/128", "-j", "ACCEPT")),
)


def host_resolvers() -> tuple[str, ...]:
    """The host's name resolvers, as its ``resolv.conf`` names them; one carrying a zone makes no rule."""
    resolvers: list[str] = []
    for line in _RESOLV_CONF.read_text(encoding="utf-8").splitlines():
        words = line.split()
        if len(words) >= 2 and words[0] == "nameserver" and "%" not in words[1]:
            resolvers.append(words[1])
    return tuple(resolvers)


def session_rules(
    tier: SandboxNetwork, way_host_addresses: Sequence[str], reach: ReachPolicy, internal_cidrs: Sequence[str]
) -> list[NetfilterRule]:
    """The rule list of a session of ``tier`` under ``reach``, its own way hosts' addresses reached."""
    way_hosts = [ip_network(address) for address in way_host_addresses]
    return [
        *_LOOPBACK,
        *(NetfilterRule(network.version, ("-d", str(network), "-j", "ACCEPT")) for network in way_hosts),
        *tier_rules(tier, host_resolvers(), internal_cidrs, reach.public_reach, reach.engine_host_addresses),
    ]


def rules_field(rules: Sequence[NetfilterRule]) -> JsonValue:
    """``rules`` as the compute record's field holds them: each its IP version, then its arguments."""
    return [[rule.ip_version, *rule.arguments] for rule in rules]


def rules_of_field(field: object) -> list[NetfilterRule]:
    """The rules a compute record's field holds; a field of another shape raises."""
    if not isinstance(field, list):
        raise ValueError(f"the record's {RULES_FIELD} is no list: {field!r}")
    rules: list[NetfilterRule] = []
    for entry in field:
        if not isinstance(entry, list) or not entry or entry[0] not in (4, 6):
            raise ValueError(f"the record's {RULES_FIELD} holds no rule: {entry!r}")
        if not all(isinstance(argument, str) for argument in entry[1:]):
            raise ValueError(f"the record's {RULES_FIELD} holds no rule: {entry!r}")
        rules.append(NetfilterRule(entry[0], tuple(entry[1:])))
    return rules


def verdict(rules: Sequence[NetfilterRule], address: str, port: int, protocol: str) -> str:
    """The verdict of the first rule matching a packet to ``address:port`` over ``protocol``; ``ACCEPT`` with none.

    A rule holding a match or a verdict the walk does not read raises.
    """
    target = ip_address(address)
    for rule in rules:
        if len(rule.arguments) % 2:
            raise ValueError(f"the walk reads no rule {rule.arguments}")
        options = dict(zip(rule.arguments[::2], rule.arguments[1::2], strict=True))
        if set(options) - _READ_OPTIONS or options.get("-j") not in _VERDICTS:
            raise ValueError(f"the walk reads no rule {rule.arguments}")
        if rule.ip_version != target.version:
            continue
        if "-d" in options and target not in ip_network(options["-d"], strict=False):
            continue
        if "-p" in options and options["-p"] != protocol:
            continue
        if "--dport" in options and int(options["--dport"]) != port:
            continue
        return options["-j"]
    return "ACCEPT"


__all__ = ["RULES_FIELD", "host_resolvers", "rules_field", "rules_of_field", "session_rules", "verdict"]
