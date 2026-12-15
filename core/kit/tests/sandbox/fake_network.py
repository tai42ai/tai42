"""The fake provider's network: each session's rule list, the probes a session answers from it, and the names resolved.

A session's rule list is its loopback accept and its own way hosts' accepts, then the kit's
:func:`~tai42_kit.sandbox.network.tier_rules` for its tier over the reach in force, as a rule-list
provider writes them; a probe walks the list first match wins, as netfilter does. The platform's
resolver answers an address as itself, :data:`SERVICE_NAME` always, the names :func:`resolving`
holds, and nothing else.
"""

from __future__ import annotations

import contextlib
import socket
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from typing import Any

from tai42_contract.sandbox import ExecResult, SandboxNetwork

from tai42_kit.net.url_guard import resolve_addresses
from tai42_kit.sandbox import Endpoint, NetworkProbe
from tai42_kit.sandbox.network import NetfilterRule, ReachPolicy, tier_rules

# The session's own resolver.
FAKE_RESOLVER = "10.1.0.2"
# The deployment's private network, as ``TAI_SANDBOX_INTERNAL_CIDRS`` states it.
INTERNAL_CIDRS = ["10.0.0.0/24"]

SERVICE_NAME = "service.conformance.test"
NETWORK_PROBE = NetworkProbe(
    connect=lambda endpoint: ["probe-connect", endpoint.host, str(endpoint.port)],
    query=lambda resolver, protocol: ["probe-query", resolver, protocol],
    resolve=lambda name: ["probe-resolve", name],
    timeout_seconds=5.0,
    loopback=Endpoint("127.0.0.1", 9),
    resolver=FAKE_RESOLVER,
    private_listener=Endpoint("10.0.0.5", 80),
    public_host=Endpoint("203.0.113.7", 80),
    public_resolver="203.0.113.53",
    service_name=SERVICE_NAME,
    service_address="10.0.0.6",
    allow_host=Endpoint("198.51.100.10", 443),
    deny_host=Endpoint("198.51.100.20", 443),
    engine_host=Endpoint("192.0.2.10", 443),
    way_host=Endpoint("192.0.2.20", 443),
    resolving=lambda name, address: resolving(name, address),
)

_answers: dict[str, str] = {SERVICE_NAME: NETWORK_PROBE.service_address}


@contextlib.contextmanager
def resolving(name: str, address: str) -> Iterator[None]:
    """Run the block with the platform's resolver answering ``name`` with ``address``."""
    _answers[name] = address
    try:
        yield
    finally:
        del _answers[name]


def getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
    """The platform's resolver in place of :func:`socket.getaddrinfo`.

    It answers an address, :data:`SERVICE_NAME` always, or a name :func:`resolving` holds.
    """
    try:
        answer = str(ip_address(host))
    except ValueError:
        if host not in _answers:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
        answer = _answers[host]
    return [(socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (answer, 0))]


@dataclass
class FakeSessionNetwork:
    """A session's tier, the way-host addresses its create resolved, and the rule list its compute holds."""

    tier: SandboxNetwork
    way_host_addresses: tuple[str, ...]
    rules: list[NetfilterRule]


def session_rules(
    tier: SandboxNetwork, way_host_addresses: Sequence[str], reach: ReachPolicy, internal_cidrs: Sequence[str]
) -> list[NetfilterRule]:
    """The rule list of a session of ``tier`` with its own ``way_host_addresses`` under ``reach``."""
    own = [
        NetfilterRule(4, ("-d", "127.0.0.0/8", "-j", "ACCEPT")),
        NetfilterRule(6, ("-d", "::1/128", "-j", "ACCEPT")),
        *(
            NetfilterRule(ip_address(address).version, ("-d", address, "-j", "ACCEPT"))
            for address in way_host_addresses
        ),
    ]
    return own + tier_rules(tier, [FAKE_RESOLVER], internal_cidrs, reach.public_reach, reach.engine_host_addresses)


def verdict(rules: Sequence[NetfilterRule], address: str, protocol: str, port: int) -> str:
    """The verdict of the first rule of ``rules`` that matches a packet to ``address``; a rule it cannot read raises."""
    target = ip_address(address)
    for rule in rules:
        if rule.ip_version != target.version:
            continue
        arguments = dict(zip(rule.arguments[::2], rule.arguments[1::2], strict=True))
        unread = set(arguments) - {"-d", "-p", "--dport", "-j"}
        if unread or "-j" not in arguments:
            raise ValueError(f"the fake reads no rule {rule.arguments}")
        if "-d" in arguments and target not in ip_network(arguments["-d"], strict=False):
            continue
        if arguments.get("-p", protocol) != protocol or int(arguments.get("--dport", port)) != port:
            continue
        return arguments["-j"]
    raise ValueError(f"no rule decides a packet to {address}")


async def answer_probe(network: FakeSessionNetwork, argv: Sequence[str]) -> ExecResult | None:
    """The result of the probe ``argv`` from inside a session of ``network``; ``None`` where ``argv`` is no probe."""
    match list(argv):
        case ["probe-connect", host, port]:
            return _exit(verdict(network.rules, host, "tcp", int(port)) == "ACCEPT")
        case ["probe-query", resolver, protocol]:
            return _exit(verdict(network.rules, resolver, protocol, 53) == "ACCEPT")
        case ["probe-resolve", name]:
            if verdict(network.rules, FAKE_RESOLVER, "udp", 53) != "ACCEPT":
                return _exit(False)
            try:
                addresses = await resolve_addresses(name)
            except socket.gaierror as failed:
                return ExecResult(exit_code=1, stdout="", stderr=str(failed))
            return ExecResult(exit_code=0, stdout="\n".join(addresses), stderr="")
        case _:
            return None


def _exit(reached: bool) -> ExecResult:
    return ExecResult(exit_code=0 if reached else 1, stdout="", stderr="")
