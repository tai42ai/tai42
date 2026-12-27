"""The sandbox network rule: the private ranges, each tier's netfilter rule bodies, and the reach policy's build.

A reach policy is the deployment's reach beyond a tier's private side: the egress tier's public
reach, from the allow-list, and the engine hosts every tier reaches, from the agent kinds'
declarations. An entry that did not build carries its error and no address; a reach holds no
private address. A lookup that fails with no word on the name keeps the addresses the reach in force
holds for it.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from typing import Literal

from tai42_contract.sandbox import SandboxNetwork

from tai42_kit.net.url_guard import resolve_addresses

logger = logging.getLogger(__name__)

type IpNetwork = IPv4Network | IPv6Network

PRIVATE_RANGES: tuple[IpNetwork, ...] = tuple(
    ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "fc00::/7",
        "fe80::/10",
    )
)

_ALLOW_LIST = "TAI_SANDBOX_EGRESS_ALLOW"
_ENGINE_HOSTS = "engine hosts"
_WAY_HOSTS = "way hosts"

# The resolver's answers that the name has no address; every other failure says nothing of the name.
_NO_SUCH_NAME = frozenset({socket.EAI_NONAME, socket.EAI_NODATA})


@dataclass(frozen=True)
class NetfilterRule:
    """The match and the verdict of one ``iptables`` (``ip_version`` 4) or ``ip6tables`` (6) line."""

    ip_version: Literal[4, 6]
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class PublicReach:
    """The egress tier's public reach: every public address, or, where ``is_list``, ``addresses`` alone."""

    is_list: bool
    addresses: tuple[IpNetwork, ...]


@dataclass(frozen=True)
class ReachEntry:
    """One entry of a build: the networks it gives, or the ``error`` it did not build with and no network."""

    name: str
    addresses: tuple[IpNetwork, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class ReachPolicy:
    """The result of one build, every entry held, built or not.

    ``unread_kinds`` holds one entry per kind whose engine hosts could not be read.
    """

    allow_list: tuple[ReachEntry, ...]
    engine_hosts: tuple[ReachEntry, ...]
    unread_kinds: tuple[ReachEntry, ...]

    @property
    def public_reach(self) -> PublicReach:
        """The egress tier's public reach; a list none of whose entries built reaches nothing public."""
        return PublicReach(is_list=bool(self.allow_list), addresses=_addresses(self.allow_list))

    @property
    def engine_host_addresses(self) -> tuple[IpNetwork, ...]:
        """The addresses of the engine hosts that built, which every tier reaches."""
        return _addresses(self.engine_hosts)


def tier_rules(
    tier: SandboxNetwork,
    resolvers: Sequence[str],
    internal_cidrs: Sequence[str],
    reach: PublicReach | None,
    engine_hosts: Sequence[IpNetwork],
    *,
    reached_target: str = "ACCEPT",
    refused_target: str = "DROP",
) -> list[NetfilterRule]:
    """The rule bodies that give ``tier`` its meaning, in the order a chain holds them.

    ``internal_cidrs`` is read for the ``internal`` tier alone and ``reach`` for the ``egress`` tier
    alone, which cannot do without it. A destination the tier reaches jumps to ``reached_target``,
    one it refuses to ``refused_target``.
    """
    rules: list[NetfilterRule] = []
    for resolver in resolvers:
        address = ip_address(resolver)
        for protocol in ("udp", "tcp"):
            match = ("-d", str(address), "-p", protocol, "--dport", "53")
            rules.append(NetfilterRule(address.version, (*match, "-j", reached_target)))
    rules += _to_each(engine_hosts, reached_target)
    match tier:
        case "none":
            return rules + _to_anywhere(refused_target)
        case "internal":
            cidrs = [ip_network(cidr, strict=False) for cidr in internal_cidrs]
            return rules + _to_each(cidrs, reached_target) + _to_anywhere(refused_target)
        case "egress":
            if reach is None:
                raise ValueError("the egress tier's rules need the public reach")
            rules += _to_each(PRIVATE_RANGES, refused_target)
            if not reach.is_list:
                return rules + _to_anywhere(reached_target)
            return rules + _to_each(reach.addresses, reached_target) + _to_anywhere(refused_target)
        case _:
            raise ValueError(f"unknown network tier {tier!r}")


def _to_each(networks: Iterable[IpNetwork], verdict: str) -> list[NetfilterRule]:
    return [NetfilterRule(network.version, ("-d", str(network), "-j", verdict)) for network in networks]


def _to_anywhere(verdict: str) -> list[NetfilterRule]:
    return [NetfilterRule(4, ("-j", verdict)), NetfilterRule(6, ("-j", verdict))]


# What a kind's engine-hosts declaration answered: its host names, or the kind's one entry that did not build.
type KindHosts = tuple[str, ...] | ReachEntry


def read_engine_hosts(declarations: Mapping[str, Callable[[], object]]) -> dict[str, KindHosts]:
    """Call each agent kind's engine-hosts declaration once, by the kind's name.

    A declaration that raises or answers anything but a list of strings is the kind's one entry,
    its error naming the value or the raise.
    """
    return {kind: _read_kind_engine_hosts(kind, declaration) for kind, declaration in declarations.items()}


async def build_reach_policy(
    allow: Sequence[str], engine_hosts: Mapping[str, KindHosts], *, in_force: ReachPolicy | None
) -> ReachPolicy:
    """Build the reach of the allow-list and of the engine hosts each kind's declaration answered.

    An entry that cannot be built never stops the others. A name whose lookup fails with no word on the name is
    the built entry ``in_force``, the reach the build is to replace, holds for it.
    """
    hosts: list[str] = []
    unread_kinds: list[ReachEntry] = []
    for declared in engine_hosts.values():
        if isinstance(declared, ReachEntry):
            unread_kinds.append(declared)
        else:
            hosts += declared
    allow_entries, host_entries = await asyncio.gather(
        _allow_entries(allow, () if in_force is None else in_force.allow_list),
        _host_entries(_ENGINE_HOSTS, hosts, () if in_force is None else in_force.engine_hosts),
    )
    return ReachPolicy(allow_entries, host_entries, tuple(unread_kinds))


async def resolve_way_hosts(hosts: Sequence[str]) -> tuple[ReachEntry, ...]:
    """One entry per distinct way host of a session: its addresses, or the error its create is refused with."""
    return await _host_entries(_WAY_HOSTS, hosts, ())


class EngineHostsDeclarationError(Exception):
    """An agent kind's engine-hosts declaration that raised, its raise the cause, or answered no list of strings."""


def declared_engine_hosts(kind: str, declaration: Callable[[], object]) -> tuple[str, ...]:
    """Call the engine-hosts ``declaration`` of the agent kind ``kind`` once; a bad answer raises, naming the kind."""
    try:
        hosts: object = declaration()
    except Exception as exc:
        raise EngineHostsDeclarationError(f"agent kind {kind} declares no valid engine hosts: {exc}") from exc
    if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
        raise EngineHostsDeclarationError(f"agent kind {kind} declares no valid engine hosts: {hosts!r}")
    return tuple(hosts)


def _read_kind_engine_hosts(kind: str, declaration: Callable[[], object]) -> KindHosts:
    try:
        return declared_engine_hosts(kind, declaration)
    except EngineHostsDeclarationError as exc:
        return ReachEntry(f"agent kind {kind}", error=str(exc))


async def _allow_entries(allow: Iterable[str], held: Sequence[ReachEntry]) -> tuple[ReachEntry, ...]:
    return tuple(await asyncio.gather(*(_allow_entry(entry, held) for entry in dict.fromkeys(allow))))


async def _allow_entry(entry: str, held: Sequence[ReachEntry]) -> ReachEntry:
    try:
        network = _ipv4_form(ip_network(entry, strict=False))
    except ValueError:
        return await _host_entry(_ALLOW_LIST, entry, held)
    if _is_private(network):
        return ReachEntry(
            entry, error=f"{_ALLOW_LIST}: {entry} overlaps a private range; the egress tier never reaches one"
        )
    return ReachEntry(entry, addresses=(network,))


async def _host_entries(source: str, hosts: Iterable[str], held: Sequence[ReachEntry]) -> tuple[ReachEntry, ...]:
    return tuple(await asyncio.gather(*(_host_entry(source, host, held) for host in dict.fromkeys(hosts))))


async def _host_entry(source: str, host: str, held: Sequence[ReachEntry]) -> ReachEntry:
    """The entry of the name ``host``; the built one of ``held`` where its lookup fails with no word on the name."""
    try:
        answers = await _resolve(host)
    except socket.gaierror as exc:
        kept = next((entry for entry in held if entry.name == host and entry.error is None), None)
        if kept is None:
            return ReachEntry(host, error=f"{source}: the lookup of {host} failed: {exc}")
        logger.warning("sandbox reach: %s: the lookup of %s failed, its addresses kept: %s", source, host, exc)
        return kept
    if not answers:
        return ReachEntry(host, error=f"{source}: {host} does not resolve")
    # A link-local answer may carry its interface (``fe80::1%eth0``), which no network takes.
    read = [(_ipv4_form(ip_network(answer.partition("%")[0])), answer) for answer in answers]
    # The resolver's order is no part of the entry: equal answer sets build equal entries.
    read.sort(key=lambda pair: (pair[0].version, pair[0], pair[1]))
    for network, answer in read:
        if _is_private(network):
            return ReachEntry(host, error=f"{source}: {host} resolves to {answer}, a private address")
    return ReachEntry(host, addresses=tuple(dict.fromkeys(network for network, _ in read)))


async def _resolve(host: str) -> list[str]:
    """Every address of ``host``; empty where it does not resolve, as a string that is no host name does not.

    A lookup that failed with no word on the name raises.
    """
    try:
        return await resolve_addresses(host)
    except socket.gaierror as exc:
        if exc.errno in _NO_SUCH_NAME:
            return []
        raise


def _ipv4_form(network: IpNetwork) -> IpNetwork:
    """The IPv4 network an IPv4-mapped IPv6 one stands for, which is where its traffic goes; any other as it is."""
    if isinstance(network, IPv6Network) and network.prefixlen >= 96:
        mapped = network.network_address.ipv4_mapped
        if mapped is not None:
            return IPv4Network((mapped, network.prefixlen - 96))
    return network


def _is_private(network: IpNetwork) -> bool:
    return any(network.version == private.version and network.overlaps(private) for private in PRIVATE_RANGES)


def _addresses(entries: Iterable[ReachEntry]) -> tuple[IpNetwork, ...]:
    return tuple(dict.fromkeys(address for entry in entries for address in entry.addresses))
