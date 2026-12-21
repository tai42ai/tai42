"""The engine's packet filter as text: the shell scripts that read and write it, and what their output says.

Each tier has a chain of its own, which the packets entering by the tier's bridge meet on both of
their paths: the engine's ``DOCKER-USER`` chain jumps to it for those the engine host forwards, and
``INPUT`` for those addressed to the engine host itself. A fourth chain holds the accepts of single
containers, keyed by MAC address, and every tier's chain goes through it first. Every script is POSIX
``sh`` and ends at its first failing command with that command's error on stderr.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterable, Sequence
from ipaddress import ip_address, ip_network
from typing import Literal

from tai42_contract.sandbox import SandboxError, SandboxNetwork
from tai42_kit.sandbox.network import NetfilterRule, ReachPolicy, tier_rules

from tai42_sandbox_docker.tier_networks import TIER_NETWORKS

type IpVersion = Literal[4, 6]

_ENGINE_CHAIN = "DOCKER-USER"
# The chains a session's packets enter the engine host's filter by: forwarded, and addressed to the host.
_ENTRY_CHAINS = (_ENGINE_CHAIN, "INPUT")
OWN_CHAIN = "TAI-SBX-OWN"
TIER_CHAINS: dict[SandboxNetwork, str] = {
    "none": "TAI-SBX-NONE",
    "internal": "TAI-SBX-INT",
    "egress": "TAI-SBX-EGR",
}

_COMMANDS: dict[IpVersion, str] = {4: "iptables", 6: "ip6tables"}

# The rule of each entry chain that reaches each tier's chain.
_JUMPS: tuple[tuple[str, ...], ...] = tuple(
    (entry, "-i", TIER_NETWORKS[tier].bridge, "-j", chain)
    for entry in _ENTRY_CHAINS
    for tier, chain in TIER_CHAINS.items()
)

# ``backend`` names the variant of a command whose table holds the engine's chain: the engine
# writes one of the two, and a rule in the other's table is never reached from it.
# ``remove_rule`` takes the exit code 1 of ``-C``, no such rule, as the removal done; any other
# is a failure to read the table.
_PRELUDE = f"""\
set -e
backend() {{
  errors=
  for variant in nft legacy; do
    if error=$("$1-$variant" -w -nL {_ENGINE_CHAIN} 2>&1 >/dev/null); then
      echo "$1-$variant"
      return
    fi
    errors="$errors$1-$variant: $error
"
  done
  printf '%s' "$errors" >&2
  return 1
}}
ensure_rule() {{
  "$command" -w -C "$@" 2>/dev/null || "$command" -w -I "$@"
}}
remove_rule() {{
  "$command" -w -D "$@" || {{
    rc=0
    "$command" -w -C "$@" || rc=$?
    test "$rc" -eq 1
  }}
}}
"""

# Prints the resolver file of the container it runs in, for :func:`parse_resolvers`.
RESOLVERS_SCRIPT = "cat /etc/resolv.conf\n"

_FAMILY_SEPARATOR = "--"


def _select_backend(ip_version: IpVersion) -> str:
    return f"command=$(backend {_COMMANDS[ip_version]})\n"


# Prints the entry chains of each IP version, for :func:`jumps_stand`; it writes nothing.
JUMPS_SCRIPT = _PRELUDE + f"echo {_FAMILY_SEPARATOR}\n".join(
    _select_backend(ip_version) + "".join(f'"$command" -w -S {entry}\n' for entry in _ENTRY_CHAINS)
    for ip_version in _COMMANDS
)


def parse_resolvers(resolv_conf: str) -> list[str]:
    """The addresses ``resolv_conf`` names as resolvers.

    One scoped to an interface (``fe80::1%eth0``) is left out: no rule can name it.
    """
    resolvers: list[str] = []
    for line in resolv_conf.splitlines():
        match line.split():
            case ["nameserver", address, *_] if "%" not in address:
                try:
                    resolvers.append(str(ip_address(address)))
                except ValueError as exc:
                    raise SandboxError(
                        f"the engine's filter could not be programmed: its resolver {address!r} is not an address"
                    ) from exc
    return list(dict.fromkeys(resolvers))


def restore_text(
    ip_version: IpVersion, resolvers: Sequence[str], internal_cidrs: Sequence[str], reach: ReachPolicy
) -> str:
    """The ``iptables-restore`` input that writes the three tiers' chains of one IP version whole.

    Under ``--noflush`` a chain it declares is emptied or made, and one it does not is left as it
    stands; the accepts' chain is therefore not declared.
    """
    chains = [f":{chain} - [0:0]" for chain in TIER_CHAINS.values()]
    rules: list[str] = []
    for tier, chain in TIER_CHAINS.items():
        rules.append(f"-A {chain} -j {OWN_CHAIN}")
        tier_bodies = tier_rules(tier, resolvers, internal_cidrs, reach.public_reach, reach.engine_host_addresses)
        rules += [f"-A {chain} {' '.join(rule.arguments)}" for rule in tier_bodies if rule.ip_version == ip_version]
    return "\n".join(["*filter", *chains, *rules, "COMMIT", ""])


def install_script(resolvers: Sequence[str], internal_cidrs: Sequence[str], reach: ReachPolicy) -> str:
    """The script that puts the whole filter in force, over none or over one that stands.

    The jumps come last: a jump to a chain that does not exist is refused, and a jump that stands
    says its chain was written whole.
    """
    script = _PRELUDE
    for ip_version in _COMMANDS:
        script += _select_backend(ip_version)
        script += f'"$command" -w -N {OWN_CHAIN} 2>/dev/null || "$command" -w -S {OWN_CHAIN} >/dev/null\n'
        script += "\"$command-restore\" --noflush -w <<'RULES'\n"
        script += restore_text(ip_version, resolvers, internal_cidrs, reach)
        script += "RULES\n"
        script += "".join(f"ensure_rule {shlex.join(jump)}\n" for jump in _JUMPS)
    return script


def jumps_stand(listing: str) -> bool:
    """Whether :data:`JUMPS_SCRIPT`'s output holds every tier's jump in both IP versions."""
    families = listing.split(f"{_FAMILY_SEPARATOR}\n")
    if len(families) != len(_COMMANDS):
        raise SandboxError(f"the engine's filter could not be read: {listing!r}")
    jumps = {f"-A {' '.join(jump)}" for jump in _JUMPS}
    return all(jumps <= set(family.splitlines()) for family in families)


def own_accepts_script(mac_address: str, addresses: Iterable[str]) -> str:
    """The script that lets the container of ``mac_address`` reach ``addresses``, each accept written once."""
    return _own_accepts("ensure_rule", mac_address, addresses)


def own_accepts_removal_script(mac_address: str, addresses: Iterable[str]) -> str:
    """The script that removes what :func:`own_accepts_script` wrote; an accept already gone is removed."""
    return _own_accepts("remove_rule", mac_address, addresses)


def _own_accepts(act: str, mac_address: str, addresses: Iterable[str]) -> str:
    accepts = [_own_accept(mac_address, address) for address in addresses]
    script = _PRELUDE
    for ip_version in _COMMANDS:
        family = [rule for rule in accepts if rule.ip_version == ip_version]
        if family:
            script += _select_backend(ip_version)
            script += "".join(f"{act} {OWN_CHAIN} {shlex.join(rule.arguments)}\n" for rule in family)
    return script


def _own_accept(mac_address: str, address: str) -> NetfilterRule:
    network = ip_network(address)
    return NetfilterRule(
        network.version, ("-m", "mac", "--mac-source", mac_address, "-d", str(network), "-j", "ACCEPT")
    )
