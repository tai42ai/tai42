"""The engine's packet filter as text: the shell scripts that read and write it, and what their output says.

The packets entering by a tier's bridge meet one of the tier's two chains on each of their paths.
The engine's ``DOCKER-USER`` chain jumps to the first for those the engine host forwards: it drops
what leaves by any tier's bridge, accepts what the tier reaches and drops the rest. ``INPUT`` jumps
to the second for those addressed to the engine host itself: it only refuses, so what the tier
reaches returns to the engine host's own rules. The accepts of single containers, keyed by MAC
address, stand in a chain of each path: the forwarded path's every tier chain goes through it right
after its drops to the tiers' bridges; the host path's refusals go through it, where a container's
own accept returns and every other packet is dropped.

A frame from one container to another on one tier's bridge is forwarded below IP and meets none of
these chains: the bridge family's ``FORWARD`` chain jumps to one that drops it.

Every script is POSIX ``sh`` and ends at its first failing command with that command's error on
stderr.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterable, Sequence
from ipaddress import ip_address, ip_network
from typing import Literal

from tai42_contract.sandbox import SandboxError, SandboxNetwork
from tai42_kit.sandbox.network import IpNetwork, NetfilterRule, ReachPolicy, tier_rules

from tai42_sandbox_docker.tier_networks import TIER_NETWORKS

type IpVersion = Literal[4, 6]

_ENGINE_CHAIN = "DOCKER-USER"
OWN_CHAIN = "TAI-SBX-OWN"
HOST_OWN_CHAIN = "TAI-SBX-OWN-IN"
TIER_CHAINS: dict[SandboxNetwork, str] = {
    "none": "TAI-SBX-NONE",
    "internal": "TAI-SBX-INT",
    "egress": "TAI-SBX-EGR",
}
HOST_TIER_CHAINS: dict[SandboxNetwork, str] = {
    "none": "TAI-SBX-NONE-IN",
    "internal": "TAI-SBX-INT-IN",
    "egress": "TAI-SBX-EGR-IN",
}
# The chains a session's packets enter the engine host's filter by, forwarded and addressed to the
# host, and the tier chains each jumps to.
_ENTRY_CHAINS: dict[str, dict[SandboxNetwork, str]] = {_ENGINE_CHAIN: TIER_CHAINS, "INPUT": HOST_TIER_CHAINS}

# The bridge family's chain, met by the frames a bridge forwards from one of its ports to another.
BRIDGE_CHAIN = "TAI-SBX-BRIDGES"
_BRIDGE_JUMP = f"FORWARD -j {BRIDGE_CHAIN}"
_BRIDGE_DROPS: tuple[str, ...] = tuple(
    f"{BRIDGE_CHAIN} --logical-in {network.bridge} -j DROP" for network in TIER_NETWORKS.values()
)

_COMMANDS: dict[IpVersion, str] = {4: "iptables", 6: "ip6tables"}

# The rule of each entry chain that reaches each tier's chain.
_JUMPS: tuple[tuple[str, ...], ...] = tuple(
    (entry, "-i", TIER_NETWORKS[tier].bridge, "-j", chain)
    for entry, chains in _ENTRY_CHAINS.items()
    for tier, chain in chains.items()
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


# Prints the entry chains of each IP version, then the bridge family's rules, for :func:`jumps_stand`; it
# writes nothing. The bridge family is saved whole: a listing of one chain fails where the chain is absent.
JUMPS_SCRIPT = _PRELUDE + f"echo {_FAMILY_SEPARATOR}\n".join(
    [
        *(
            _select_backend(ip_version) + "".join(f'"$command" -w -S {entry}\n' for entry in _ENTRY_CHAINS)
            for ip_version in _COMMANDS
        ),
        "ebtables-nft-save\n",
    ]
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
    """The ``iptables-restore`` input that writes the tiers' chains of both paths of one IP version whole.

    Under ``--noflush`` a chain it declares is emptied or made, and one it does not is left as it
    stands; the accepts' chains are therefore not declared.
    """
    chains = [f":{chain} - [0:0]" for chain in (*TIER_CHAINS.values(), *HOST_TIER_CHAINS.values())]
    rules: list[str] = []
    for tier, chain in TIER_CHAINS.items():
        rules += [f"-A {chain} -o {network.bridge} -j DROP" for network in TIER_NETWORKS.values()]
        rules.append(f"-A {chain} -j {OWN_CHAIN}")
        bodies = tier_rules(tier, resolvers, internal_cidrs, reach.public_reach, reach.engine_host_addresses)
        rules += _rule_lines(chain, bodies, ip_version)
    for tier, chain in HOST_TIER_CHAINS.items():
        bodies = tier_rules(
            tier,
            resolvers,
            internal_cidrs,
            reach.public_reach,
            reach.engine_host_addresses,
            reached_target="RETURN",
            refused_target=HOST_OWN_CHAIN,
        )
        rules += _rule_lines(chain, bodies, ip_version)
    return "\n".join(["*filter", *chains, *rules, "COMMIT", ""])


def _rule_lines(chain: str, bodies: Iterable[NetfilterRule], ip_version: IpVersion) -> list[str]:
    return [f"-A {chain} {' '.join(rule.arguments)}" for rule in bodies if rule.ip_version == ip_version]


def bridge_restore_text() -> str:
    """The ``ebtables-nft-restore`` input that writes the bridge family's chain whole under ``--noflush``."""
    return "\n".join(["*filter", f":{BRIDGE_CHAIN} RETURN", *(f"-A {drop}" for drop in _BRIDGE_DROPS), ""])


def _install_bridge_chain() -> str:
    # ``ebtables-nft`` has no command that checks for a rule, so the jump is looked for in the saved rules.
    return (
        "ebtables-nft-restore --noflush <<'RULES'\n"
        f"{bridge_restore_text()}"
        "RULES\n"
        "bridge_rules=$(ebtables-nft-save)\n"
        'case "$bridge_rules" in\n'
        f'*"\n-A {_BRIDGE_JUMP}\n"*) ;;\n'
        f"*) ebtables-nft -I {_BRIDGE_JUMP} ;;\n"
        "esac\n"
    )


def install_script(resolvers: Sequence[str], internal_cidrs: Sequence[str], reach: ReachPolicy) -> str:
    """The script that puts the whole filter in force, over none or over one that stands.

    Each family's jumps come after its chains: a jump to a chain that does not exist is refused, and
    a jump that stands says its chain was written whole. The bridge family comes last. The host path's
    accepts' chain ends in a drop, appended where absent; every accept is inserted ahead of it.
    """
    script = _PRELUDE
    for ip_version in _COMMANDS:
        script += _select_backend(ip_version)
        for chain in (OWN_CHAIN, HOST_OWN_CHAIN):
            script += f'"$command" -w -N {chain} 2>/dev/null || "$command" -w -S {chain} >/dev/null\n'
        drop = f"{HOST_OWN_CHAIN} -j DROP"
        script += f'"$command" -w -C {drop} 2>/dev/null || "$command" -w -A {drop}\n'
        script += "\"$command-restore\" --noflush -w <<'RULES'\n"
        script += restore_text(ip_version, resolvers, internal_cidrs, reach)
        script += "RULES\n"
        script += "".join(f"ensure_rule {shlex.join(jump)}\n" for jump in _JUMPS)
    return script + _install_bridge_chain()


def jumps_stand(listing: str) -> bool:
    """Whether :data:`JUMPS_SCRIPT`'s output has each tier's jump in both IP versions and the bridge family's rules."""
    families = listing.split(f"{_FAMILY_SEPARATOR}\n")
    if len(families) != len(_COMMANDS) + 1:
        raise SandboxError(f"the engine's filter could not be read: {listing!r}")
    *ip_families, bridge_family = families
    jumps = {f"-A {' '.join(jump)}" for jump in _JUMPS}
    bridge_rules = {f"-A {rule}" for rule in (_BRIDGE_JUMP, *_BRIDGE_DROPS)}
    return all(jumps <= set(family.splitlines()) for family in ip_families) and bridge_rules <= set(
        bridge_family.splitlines()
    )


def own_accepts_script(mac_address: str, addresses: Iterable[str]) -> str:
    """The script that lets the container of ``mac_address`` reach ``addresses``, each accept written once.

    On the host path an accept returns the packet to the engine host's own rules.
    """
    return _own_accepts("ensure_rule", mac_address, addresses)


def own_accepts_removal_script(mac_address: str, addresses: Iterable[str]) -> str:
    """The script that removes what :func:`own_accepts_script` wrote; an accept already gone is removed."""
    return _own_accepts("remove_rule", mac_address, addresses)


# Each path's accepts' chain and the target its accept jumps to.
_OWN_ACCEPTS = ((OWN_CHAIN, "ACCEPT"), (HOST_OWN_CHAIN, "RETURN"))


def _own_accepts(act: str, mac_address: str, addresses: Iterable[str]) -> str:
    networks = [ip_network(address) for address in addresses]
    script = _PRELUDE
    for ip_version in _COMMANDS:
        family = [network for network in networks if network.version == ip_version]
        if family:
            script += _select_backend(ip_version)
            script += "".join(
                f"{act} {chain} {shlex.join(_own_accept(mac_address, network, target))}\n"
                for chain, target in _OWN_ACCEPTS
                for network in family
            )
    return script


def _own_accept(mac_address: str, network: IpNetwork, target: str) -> tuple[str, ...]:
    return ("-m", "mac", "--mac-source", mac_address, "-d", str(network), "-j", target)
