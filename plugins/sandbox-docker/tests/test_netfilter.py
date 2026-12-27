"""The filter's texts, and its scripts run under a real shell over stand-in ``iptables`` commands.

A stand-in writes each call to a log and answers it as the test says; no packet filter is touched.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import ip_network
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy

from tai42_sandbox_docker.netfilter import (
    JUMPS_SCRIPT,
    RESOLVERS_SCRIPT,
    IpVersion,
    install_script,
    jumps_stand,
    own_accepts_removal_script,
    own_accepts_script,
    parse_resolvers,
    restore_text,
)

_MAC = "02:00:5e:10:00:01"
_RESOLVERS = ["10.0.2.3", "fd00::3"]
_INTERNAL_CIDRS = ["172.20.0.0/16", "fd12::/64"]
_TIER_BRIDGES = (("tai-sbx-none0", "TAI-SBX-NONE"), ("tai-sbx-int0", "TAI-SBX-INT"), ("tai-sbx-egr0", "TAI-SBX-EGR"))
_HOST_TIER_BRIDGES = tuple((bridge, f"{chain}-IN") for bridge, chain in _TIER_BRIDGES)
_ENTRY_CHAINS = {"DOCKER-USER": _TIER_BRIDGES, "INPUT": _HOST_TIER_BRIDGES}


def _built(*networks: str) -> tuple[ReachEntry, ...]:
    return tuple(ReachEntry(network, addresses=(ip_network(network),)) for network in networks)


_OPEN = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())
_LISTED = ReachPolicy(
    allow_list=(*_built("198.51.100.0/24", "2001:db8:a::/48"), ReachEntry("gone.example", error="does not resolve")),
    engine_hosts=_built("203.0.113.7/32", "2001:db8:b::7/128"),
    unread_kinds=(),
)

_STAND_IN = """\
#!/bin/sh
call="${0##*/} $*"
echo "$call" >> "$STAND_IN/calls"
case "${0##*/}" in *-restore) cat >> "$STAND_IN/calls" ;; esac
while read -r code answered; do
  if [ "$answered" = "$call" ]; then
    echo "answer $code to $call" >&2
    exit "$code"
  fi
done < "$STAND_IN/answers"
case "$call" in *" -S DOCKER-USER" | *" -S INPUT") cat "$STAND_IN/${0##*/}.${call##* }.listing" ;; esac
"""


@dataclass
class _Engine:
    """The stand-in commands of one directory; a call is answered 0 unless ``run`` is told another code."""

    directory: Path
    calls: list[str] = field(default_factory=list)

    def run(
        self,
        script: str,
        answers: Mapping[str, int] | None = None,
        listings: Mapping[tuple[str, str], str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        for command in ("iptables", "ip6tables"):
            for name in (f"{command}-nft", f"{command}-legacy", f"{command}-nft-restore", f"{command}-legacy-restore"):
                stand_in = self.directory / name
                stand_in.write_text(_STAND_IN)
                stand_in.chmod(0o755)
        lines = [f"{code} {call}\n" for call, code in (answers or {}).items()]
        (self.directory / "answers").write_text("".join(lines))
        (self.directory / "calls").write_text("")
        for (command, chain), listing in (listings or {}).items():
            (self.directory / f"{command}.{chain}.listing").write_text(listing)
        result = subprocess.run(
            ["sh", "-c", script],
            env={"PATH": f"{self.directory}:{os.environ['PATH']}", "STAND_IN": str(self.directory)},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.calls = (self.directory / "calls").read_text().splitlines()
        return result


@pytest.fixture
def engine(tmp_path: Path) -> _Engine:
    return _Engine(tmp_path)


# -- the resolvers -----------------------------------------------------------


def test_the_resolvers_are_the_nameserver_lines_each_once() -> None:
    resolv_conf = (
        "# nameserver 192.0.2.9\n; nameserver 192.0.2.8\n\nsearch example.com\nnameserver 10.0.2.3\n"
        "nameserver\tfd00:0::3 # the second\nnameserver 10.0.2.3\noptions ndots:0\n"
    )
    assert parse_resolvers(resolv_conf) == ["10.0.2.3", "fd00::3"]


def test_a_resolver_scoped_to_an_interface_makes_no_rule() -> None:
    assert parse_resolvers("nameserver fe80::1%eth0\nnameserver 10.0.2.3\n") == ["10.0.2.3"]


def test_no_nameserver_line_is_no_resolver() -> None:
    assert parse_resolvers("search example.com\n") == []


def test_a_resolver_that_is_no_address_is_an_error_naming_it() -> None:
    with pytest.raises(SandboxError, match=r"could not be programmed: its resolver 'resolver\.example'"):
        parse_resolvers("nameserver resolver.example\n")


def test_the_resolvers_script_prints_the_containers_resolver_file() -> None:
    assert RESOLVERS_SCRIPT == "cat /etc/resolv.conf\n"


# -- the restore text --------------------------------------------------------


def test_the_ipv4_restore_text() -> None:
    assert restore_text(4, _RESOLVERS, _INTERNAL_CIDRS, _LISTED) == (
        "*filter\n"
        ":TAI-SBX-NONE - [0:0]\n"
        ":TAI-SBX-INT - [0:0]\n"
        ":TAI-SBX-EGR - [0:0]\n"
        ":TAI-SBX-NONE-IN - [0:0]\n"
        ":TAI-SBX-INT-IN - [0:0]\n"
        ":TAI-SBX-EGR-IN - [0:0]\n"
        "-A TAI-SBX-NONE -j TAI-SBX-OWN\n"
        "-A TAI-SBX-NONE -d 10.0.2.3 -p udp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-NONE -d 10.0.2.3 -p tcp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-NONE -d 203.0.113.7/32 -j ACCEPT\n"
        "-A TAI-SBX-NONE -j DROP\n"
        "-A TAI-SBX-INT -j TAI-SBX-OWN\n"
        "-A TAI-SBX-INT -d 10.0.2.3 -p udp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-INT -d 10.0.2.3 -p tcp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-INT -d 203.0.113.7/32 -j ACCEPT\n"
        "-A TAI-SBX-INT -d 172.20.0.0/16 -j ACCEPT\n"
        "-A TAI-SBX-INT -j DROP\n"
        "-A TAI-SBX-EGR -j TAI-SBX-OWN\n"
        "-A TAI-SBX-EGR -d 10.0.2.3 -p udp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-EGR -d 10.0.2.3 -p tcp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-EGR -d 203.0.113.7/32 -j ACCEPT\n"
        "-A TAI-SBX-EGR -d 10.0.0.0/8 -j DROP\n"
        "-A TAI-SBX-EGR -d 172.16.0.0/12 -j DROP\n"
        "-A TAI-SBX-EGR -d 192.168.0.0/16 -j DROP\n"
        "-A TAI-SBX-EGR -d 169.254.0.0/16 -j DROP\n"
        "-A TAI-SBX-EGR -d 100.64.0.0/10 -j DROP\n"
        "-A TAI-SBX-EGR -d 198.51.100.0/24 -j ACCEPT\n"
        "-A TAI-SBX-EGR -j DROP\n"
        "-A TAI-SBX-NONE-IN -d 10.0.2.3 -p udp --dport 53 -j RETURN\n"
        "-A TAI-SBX-NONE-IN -d 10.0.2.3 -p tcp --dport 53 -j RETURN\n"
        "-A TAI-SBX-NONE-IN -d 203.0.113.7/32 -j RETURN\n"
        "-A TAI-SBX-NONE-IN -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-INT-IN -d 10.0.2.3 -p udp --dport 53 -j RETURN\n"
        "-A TAI-SBX-INT-IN -d 10.0.2.3 -p tcp --dport 53 -j RETURN\n"
        "-A TAI-SBX-INT-IN -d 203.0.113.7/32 -j RETURN\n"
        "-A TAI-SBX-INT-IN -d 172.20.0.0/16 -j RETURN\n"
        "-A TAI-SBX-INT-IN -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 10.0.2.3 -p udp --dport 53 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -d 10.0.2.3 -p tcp --dport 53 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -d 203.0.113.7/32 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -d 10.0.0.0/8 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 172.16.0.0/12 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 192.168.0.0/16 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 169.254.0.0/16 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 100.64.0.0/10 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 198.51.100.0/24 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -j TAI-SBX-OWN-IN\n"
        "COMMIT\n"
    )


def test_the_ipv6_restore_text() -> None:
    assert restore_text(6, _RESOLVERS, _INTERNAL_CIDRS, _LISTED) == (
        "*filter\n"
        ":TAI-SBX-NONE - [0:0]\n"
        ":TAI-SBX-INT - [0:0]\n"
        ":TAI-SBX-EGR - [0:0]\n"
        ":TAI-SBX-NONE-IN - [0:0]\n"
        ":TAI-SBX-INT-IN - [0:0]\n"
        ":TAI-SBX-EGR-IN - [0:0]\n"
        "-A TAI-SBX-NONE -j TAI-SBX-OWN\n"
        "-A TAI-SBX-NONE -d fd00::3 -p udp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-NONE -d fd00::3 -p tcp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-NONE -d 2001:db8:b::7/128 -j ACCEPT\n"
        "-A TAI-SBX-NONE -j DROP\n"
        "-A TAI-SBX-INT -j TAI-SBX-OWN\n"
        "-A TAI-SBX-INT -d fd00::3 -p udp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-INT -d fd00::3 -p tcp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-INT -d 2001:db8:b::7/128 -j ACCEPT\n"
        "-A TAI-SBX-INT -d fd12::/64 -j ACCEPT\n"
        "-A TAI-SBX-INT -j DROP\n"
        "-A TAI-SBX-EGR -j TAI-SBX-OWN\n"
        "-A TAI-SBX-EGR -d fd00::3 -p udp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-EGR -d fd00::3 -p tcp --dport 53 -j ACCEPT\n"
        "-A TAI-SBX-EGR -d 2001:db8:b::7/128 -j ACCEPT\n"
        "-A TAI-SBX-EGR -d fc00::/7 -j DROP\n"
        "-A TAI-SBX-EGR -d fe80::/10 -j DROP\n"
        "-A TAI-SBX-EGR -d 2001:db8:a::/48 -j ACCEPT\n"
        "-A TAI-SBX-EGR -j DROP\n"
        "-A TAI-SBX-NONE-IN -d fd00::3 -p udp --dport 53 -j RETURN\n"
        "-A TAI-SBX-NONE-IN -d fd00::3 -p tcp --dport 53 -j RETURN\n"
        "-A TAI-SBX-NONE-IN -d 2001:db8:b::7/128 -j RETURN\n"
        "-A TAI-SBX-NONE-IN -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-INT-IN -d fd00::3 -p udp --dport 53 -j RETURN\n"
        "-A TAI-SBX-INT-IN -d fd00::3 -p tcp --dport 53 -j RETURN\n"
        "-A TAI-SBX-INT-IN -d 2001:db8:b::7/128 -j RETURN\n"
        "-A TAI-SBX-INT-IN -d fd12::/64 -j RETURN\n"
        "-A TAI-SBX-INT-IN -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d fd00::3 -p udp --dport 53 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -d fd00::3 -p tcp --dport 53 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -d 2001:db8:b::7/128 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -d fc00::/7 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d fe80::/10 -j TAI-SBX-OWN-IN\n"
        "-A TAI-SBX-EGR-IN -d 2001:db8:a::/48 -j RETURN\n"
        "-A TAI-SBX-EGR-IN -j TAI-SBX-OWN-IN\n"
        "COMMIT\n"
    )


def test_with_no_allow_list_the_egress_chains_end_in_what_is_reached_and_the_others_in_a_refusal() -> None:
    rules = restore_text(4, [], [], _OPEN).splitlines()
    last = {rule.split()[1]: rule for rule in rules if rule.startswith("-A")}
    assert list(last.values()) == [
        "-A TAI-SBX-NONE -j DROP",
        "-A TAI-SBX-INT -j DROP",
        "-A TAI-SBX-EGR -j ACCEPT",
        "-A TAI-SBX-NONE-IN -j TAI-SBX-OWN-IN",
        "-A TAI-SBX-INT-IN -j TAI-SBX-OWN-IN",
        "-A TAI-SBX-EGR-IN -j RETURN",
    ]


# -- the install -------------------------------------------------------------


def _installed(command: str, text: str) -> list[str]:
    """The calls of one family's install over an engine whose filter already stands."""
    return [
        f"{command} -w -nL DOCKER-USER",
        f"{command} -w -N TAI-SBX-OWN",
        f"{command} -w -N TAI-SBX-OWN-IN",
        f"{command} -w -C TAI-SBX-OWN-IN -j DROP",
        f"{command}-restore --noflush -w",
        *text.splitlines(),
        *(
            f"{command} -w -C {entry} -i {bridge} -j {chain}"
            for entry, bridges in _ENTRY_CHAINS.items()
            for bridge, chain in bridges
        ),
    ]


def test_the_install_writes_each_family_its_chains_first_and_its_jumps_last(engine: _Engine) -> None:
    result = engine.run(install_script(_RESOLVERS, _INTERNAL_CIDRS, _LISTED))
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert engine.calls == [
        *_installed("iptables-nft", restore_text(4, _RESOLVERS, _INTERNAL_CIDRS, _LISTED)),
        *_installed("ip6tables-nft", restore_text(6, _RESOLVERS, _INTERNAL_CIDRS, _LISTED)),
    ]


def test_a_sessions_packets_to_the_engine_host_itself_meet_its_tiers_host_chain(engine: _Engine) -> None:
    # A packet a session sends to an address of the engine host enters INPUT, which DOCKER-USER never sees.
    result = engine.run(install_script([], [], _OPEN))
    assert result.returncode == 0
    for command in ("iptables-nft", "ip6tables-nft"):
        assert [call for call in engine.calls if call.startswith(f"{command} -w -C INPUT ")] == [
            f"{command} -w -C INPUT -i {bridge} -j {chain}" for bridge, chain in _HOST_TIER_BRIDGES
        ]


def test_the_host_paths_accepts_chain_gets_its_drop_appended_where_absent(engine: _Engine) -> None:
    result = engine.run(install_script([], [], _OPEN), {"iptables-nft -w -C TAI-SBX-OWN-IN -j DROP": 1})
    assert result.returncode == 0
    assert [call for call in engine.calls if " -A " in call] == ["iptables-nft -w -A TAI-SBX-OWN-IN -j DROP"]


_VERDICTS = frozenset({"ACCEPT", "DROP", "RETURN"})
_FAMILIES: tuple[tuple[str, IpVersion], ...] = (("iptables-nft", 4), ("ip6tables-nft", 6))


def _rules_written(command: str, ip_version: IpVersion, calls: list[str]) -> list[str]:
    """The rules one family holds after ``calls``: the restore text's, and each one a call ensured or appended."""
    rules = restore_text(ip_version, _RESOLVERS, _INTERNAL_CIDRS, _LISTED).splitlines()
    for call in calls:
        words = call.split()
        if words[:1] == [command] and words[2:3] in (["-C"], ["-A"]):
            rules.append(" ".join(["-A", *words[3:]]))
    return rules


def _verdicts_from(entry: str, rules: list[str]) -> set[str]:
    """Every verdict a packet entering ``entry`` can meet, through each chain a rule jumps to."""
    verdicts: set[str] = set()
    chains, seen = [entry], set()
    while chains:
        chain = chains.pop()
        seen.add(chain)
        for words in (rule.split() for rule in rules):
            if words[:2] == ["-A", chain]:
                target = words[words.index("-j") + 1]
                if target in _VERDICTS:
                    verdicts.add(target)
                elif target not in seen:
                    chains.append(target)
    return verdicts


def test_on_a_packet_to_the_engine_host_itself_the_filter_only_refuses(engine: _Engine) -> None:
    # What a tier, or a container's own accept, lets through goes on to the engine host's own rules.
    assert engine.run(install_script(_RESOLVERS, _INTERNAL_CIDRS, _LISTED)).returncode == 0
    calls = engine.calls
    assert engine.run(own_accepts_script(_MAC, ["192.0.2.1", "2001:db8::1"])).returncode == 0
    calls += engine.calls
    for command, ip_version in _FAMILIES:
        rules = _rules_written(command, ip_version, calls)
        assert _verdicts_from("INPUT", rules) == {"RETURN", "DROP"}
        assert _verdicts_from("DOCKER-USER", rules) == {"ACCEPT", "DROP"}


def test_a_jump_that_does_not_stand_is_inserted(engine: _Engine) -> None:
    jump = "DOCKER-USER -i tai-sbx-int0 -j TAI-SBX-INT"
    result = engine.run(install_script([], [], _OPEN), {f"iptables-nft -w -C {jump}": 1})
    assert result.returncode == 0
    assert [call for call in engine.calls if " -I " in call] == [f"iptables-nft -w -I {jump}"]


def test_the_accepts_chain_that_stands_is_left_as_it_is(engine: _Engine) -> None:
    result = engine.run(install_script([], [], _OPEN), {"iptables-nft -w -N TAI-SBX-OWN": 1})
    assert result.returncode == 0
    assert "iptables-nft -w -S TAI-SBX-OWN" in engine.calls
    assert ":TAI-SBX-OWN - [0:0]" not in engine.calls


def test_the_rules_go_to_the_backend_that_holds_the_engines_chain(engine: _Engine) -> None:
    result = engine.run(install_script([], [], _OPEN), {"iptables-nft -w -nL DOCKER-USER": 1})
    assert (result.returncode, result.stderr) == (0, "")
    assert engine.calls == [
        "iptables-nft -w -nL DOCKER-USER",
        *_installed("iptables-legacy", restore_text(4, [], [], _OPEN)),
        *_installed("ip6tables-nft", restore_text(6, [], [], _OPEN)),
    ]


def test_an_engine_whose_chain_neither_backend_holds_fails_the_install_with_both_errors(engine: _Engine) -> None:
    answers = {"iptables-nft -w -nL DOCKER-USER": 4, "iptables-legacy -w -nL DOCKER-USER": 1}
    result = engine.run(install_script([], [], _OPEN), answers)
    assert result.returncode != 0
    assert result.stderr == (
        "iptables-nft: answer 4 to iptables-nft -w -nL DOCKER-USER\n"
        "iptables-legacy: answer 1 to iptables-legacy -w -nL DOCKER-USER\n"
    )
    assert engine.calls == list(answers)


@pytest.mark.parametrize(
    ("answers", "refused"),
    [
        ({"-w -N TAI-SBX-OWN": 1, "-w -S TAI-SBX-OWN": 4}, "-w -S TAI-SBX-OWN"),
        (
            {
                "-w -C DOCKER-USER -i tai-sbx-none0 -j TAI-SBX-NONE": 4,
                "-w -I DOCKER-USER -i tai-sbx-none0 -j TAI-SBX-NONE": 4,
            },
            "-w -I DOCKER-USER -i tai-sbx-none0 -j TAI-SBX-NONE",
        ),
    ],
)
def test_a_command_that_fails_ends_the_install_with_its_error(
    engine: _Engine, answers: dict[str, int], refused: str
) -> None:
    result = engine.run(install_script([], [], _OPEN), {f"iptables-nft {call}": code for call, code in answers.items()})
    assert result.returncode == 4
    assert result.stderr == f"answer 4 to iptables-nft {refused}\n"
    assert engine.calls[-1] == f"iptables-nft {refused}"


def test_a_refused_restore_ends_the_install_before_any_jump(engine: _Engine) -> None:
    result = engine.run(install_script([], [], _OPEN), {"iptables-nft-restore --noflush -w": 2})
    assert result.returncode == 2
    assert result.stderr == "answer 2 to iptables-nft-restore --noflush -w\n"
    assert engine.calls[-1] == "COMMIT"


# -- whether the filter stands -----------------------------------------------


def _jumps(entry: str, bridges: tuple[tuple[str, str], ...] = _TIER_BRIDGES) -> str:
    return "".join(f"-A {entry} -i {bridge} -j {chain}\n" for bridge, chain in reversed(bridges))


_FORWARDED = f"-N DOCKER-USER\n{_jumps('DOCKER-USER')}-A DOCKER-USER -j RETURN\n"
_TO_THE_HOST = f"-P INPUT ACCEPT\n{_jumps('INPUT', _HOST_TIER_BRIDGES)}"
_FORWARDED_ONE_MISSING = f"-N DOCKER-USER\n{_jumps('DOCKER-USER', _TIER_BRIDGES[:2])}-A DOCKER-USER -j RETURN\n"
_TO_THE_HOST_ONE_MISSING = f"-P INPUT ACCEPT\n{_jumps('INPUT', _HOST_TIER_BRIDGES[1:])}"


@pytest.mark.parametrize(
    ("ipv4", "ipv6", "stands"),
    [
        ((_FORWARDED, _TO_THE_HOST), (_FORWARDED, _TO_THE_HOST), True),
        ((_FORWARDED_ONE_MISSING, _TO_THE_HOST), (_FORWARDED, _TO_THE_HOST), False),
        ((_FORWARDED, _TO_THE_HOST), (_FORWARDED, _TO_THE_HOST_ONE_MISSING), False),
        (("-N DOCKER-USER\n", "-P INPUT ACCEPT\n"), ("-N DOCKER-USER\n", "-P INPUT ACCEPT\n"), False),
    ],
)
def test_the_filter_stands_where_every_jump_does_in_both_families(
    engine: _Engine, ipv4: tuple[str, str], ipv6: tuple[str, str], stands: bool
) -> None:
    listings = {
        (command, entry): listing
        for command, family in (("iptables-nft", ipv4), ("ip6tables-nft", ipv6))
        for entry, listing in zip(_ENTRY_CHAINS, family, strict=True)
    }
    result = engine.run(JUMPS_SCRIPT, listings=listings)
    assert (result.returncode, result.stderr) == (0, "")
    assert jumps_stand(result.stdout) is stands
    # It only reads.
    assert engine.calls == [
        f"{command} -w {act}"
        for command in ("iptables-nft", "ip6tables-nft")
        for act in ("-nL DOCKER-USER", "-S DOCKER-USER", "-S INPUT")
    ]


def test_a_filter_with_no_jump_from_input_does_not_stand() -> None:
    assert not jumps_stand(f"{_FORWARDED}--\n{_FORWARDED}")


def test_a_chain_that_cannot_be_read_is_a_failure_never_an_absent_filter(engine: _Engine) -> None:
    listings = {("iptables-nft", "DOCKER-USER"): _FORWARDED, ("iptables-nft", "INPUT"): _TO_THE_HOST}
    result = engine.run(JUMPS_SCRIPT, {"ip6tables-nft -w -S DOCKER-USER": 4}, listings=listings)
    assert result.returncode == 4
    assert result.stderr == "answer 4 to ip6tables-nft -w -S DOCKER-USER\n"


def test_an_output_that_is_not_both_families_is_an_error() -> None:
    with pytest.raises(SandboxError, match="could not be read"):
        jumps_stand(_FORWARDED + _TO_THE_HOST)


# -- a container's own accepts -----------------------------------------------

_ACCEPT_V4 = f"TAI-SBX-OWN -m mac --mac-source {_MAC} -d 192.0.2.1/32 -j ACCEPT"
_ACCEPT_V6 = f"TAI-SBX-OWN -m mac --mac-source {_MAC} -d 2001:db8::1/128 -j ACCEPT"
_HOST_ACCEPT_V4 = f"TAI-SBX-OWN-IN -m mac --mac-source {_MAC} -d 192.0.2.1/32 -j RETURN"
_HOST_ACCEPT_V6 = f"TAI-SBX-OWN-IN -m mac --mac-source {_MAC} -d 2001:db8::1/128 -j RETURN"


def test_a_containers_accepts_are_written_where_absent_each_in_its_family(engine: _Engine) -> None:
    result = engine.run(
        own_accepts_script(_MAC, ["192.0.2.1", "2001:db8::1/128"]), {f"iptables-nft -w -C {_ACCEPT_V4}": 1}
    )
    assert (result.returncode, result.stderr) == (0, "")
    assert engine.calls == [
        "iptables-nft -w -nL DOCKER-USER",
        f"iptables-nft -w -C {_ACCEPT_V4}",
        f"iptables-nft -w -I {_ACCEPT_V4}",
        f"iptables-nft -w -C {_HOST_ACCEPT_V4}",
        "ip6tables-nft -w -nL DOCKER-USER",
        f"ip6tables-nft -w -C {_ACCEPT_V6}",
        f"ip6tables-nft -w -C {_HOST_ACCEPT_V6}",
    ]


def test_a_family_with_no_accept_is_not_touched(engine: _Engine) -> None:
    assert engine.run(own_accepts_script(_MAC, ["2001:db8::1"])).returncode == 0
    assert engine.calls == [
        "ip6tables-nft -w -nL DOCKER-USER",
        f"ip6tables-nft -w -C {_ACCEPT_V6}",
        f"ip6tables-nft -w -C {_HOST_ACCEPT_V6}",
    ]


def test_a_containers_accepts_are_removed(engine: _Engine) -> None:
    assert engine.run(own_accepts_removal_script(_MAC, ["192.0.2.1", "2001:db8::1"])).returncode == 0
    assert engine.calls == [
        "iptables-nft -w -nL DOCKER-USER",
        f"iptables-nft -w -D {_ACCEPT_V4}",
        f"iptables-nft -w -D {_HOST_ACCEPT_V4}",
        "ip6tables-nft -w -nL DOCKER-USER",
        f"ip6tables-nft -w -D {_ACCEPT_V6}",
        f"ip6tables-nft -w -D {_HOST_ACCEPT_V6}",
    ]


@pytest.mark.parametrize(("check", "removed"), [(1, True), (0, False), (2, False), (4, False)])
def test_a_refused_removal_is_done_only_where_no_such_rule_stands(engine: _Engine, check: int, removed: bool) -> None:
    answers = {f"iptables-nft -w -D {_ACCEPT_V4}": 1, f"iptables-nft -w -C {_ACCEPT_V4}": check}
    result = engine.run(own_accepts_removal_script(_MAC, ["192.0.2.1", "198.51.100.1"]), answers)
    assert (result.returncode == 0) is removed
    # A refusal ends the script: the last accept is reached only where the first is gone.
    last = f"iptables-nft -w -D {_HOST_ACCEPT_V4.replace('192.0.2.1', '198.51.100.1')}"
    assert (engine.calls[-1] == last) is removed
