"""The fake provider's rule lists and the probe that walks them, with no stack."""

from __future__ import annotations

import socket
from ipaddress import ip_network
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxNetwork, SandboxSessionSpec
from tai42_kit.sandbox import (
    ComputeMarkers,
    NetfilterRule,
    ReachEntry,
    ReachPolicy,
    SessionFacts,
    make_compute_directory,
    write_session_facts,
)

from tai42_e2e_fixtures import sandbox_network
from tai42_e2e_fixtures.sandbox_computes import compute_parent
from tai42_e2e_fixtures.sandbox_network import (
    RULES_FIELD,
    host_resolvers,
    rules_field,
    rules_of_field,
    session_rules,
    verdict,
)
from tai42_e2e_fixtures.sandbox_probe import DROPPED, REACHED, UNANSWERED, main

_RESOLVER = "192.0.2.53"
_ENGINE = "198.51.100.7"
_ALLOWED = "203.0.113.0/24"
_WAY = "198.51.100.99"


@pytest.fixture(autouse=True)
def one_resolver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    resolv = tmp_path / "resolv.conf"
    resolv.write_text(f"search example.test\nnameserver {_RESOLVER}\nnameserver fe80::1%eth0\n", encoding="utf-8")
    monkeypatch.setattr(sandbox_network, "_RESOLV_CONF", resolv)


def _reach(*, allow: tuple[str, ...] = ()) -> ReachPolicy:
    return ReachPolicy(
        allow_list=tuple(ReachEntry(entry, (ip_network(entry),)) for entry in allow),
        engine_hosts=(ReachEntry("engine.example.test", (ip_network(_ENGINE),)),),
        unread_kinds=(),
    )


def _rules(tier: SandboxNetwork, *, allow: tuple[str, ...] = (), way: tuple[str, ...] = ()) -> list[NetfilterRule]:
    return session_rules(tier, way, _reach(allow=allow), ["10.0.0.0/8"])


def test_the_host_s_resolvers_are_its_nameserver_lines_one_with_a_zone_left_out(tmp_path: Path) -> None:
    assert host_resolvers() == (_RESOLVER,)


@pytest.mark.parametrize(
    ("tier", "address", "port", "expected"),
    [
        ("none", "127.0.0.1", 8080, "ACCEPT"),
        ("none", _RESOLVER, 53, "ACCEPT"),
        ("none", _RESOLVER, 80, "DROP"),
        ("none", _ENGINE, 443, "ACCEPT"),
        ("none", "10.1.2.3", 80, "DROP"),
        ("none", "8.8.8.8", 443, "DROP"),
        ("internal", "10.1.2.3", 80, "ACCEPT"),
        ("internal", _ENGINE, 443, "ACCEPT"),
        ("internal", "8.8.8.8", 53, "DROP"),
        ("egress", "8.8.8.8", 443, "ACCEPT"),
        ("egress", "10.1.2.3", 80, "DROP"),
        ("egress", "169.254.169.254", 80, "DROP"),
        ("egress", "::1", 80, "ACCEPT"),
    ],
)
def test_each_tier_s_list_walks_first_match_wins(tier: SandboxNetwork, address: str, port: int, expected: str) -> None:
    assert verdict(_rules(tier), address, port, "tcp") == expected


def test_an_allow_list_reaches_its_entries_and_the_engine_hosts_alone() -> None:
    rules = _rules("egress", allow=(_ALLOWED,))
    assert verdict(rules, "203.0.113.5", 443, "tcp") == "ACCEPT"
    assert verdict(rules, _ENGINE, 443, "tcp") == "ACCEPT"
    assert verdict(rules, "8.8.8.8", 443, "tcp") == "DROP"


def test_a_session_s_way_hosts_are_reached_on_its_tier_and_on_no_other_session_s() -> None:
    assert verdict(_rules("none", way=(_WAY,)), _WAY, 443, "tcp") == "ACCEPT"
    assert verdict(_rules("none"), _WAY, 443, "tcp") == "DROP"


def test_a_port_53_rule_matches_its_protocol_alone() -> None:
    rules = [NetfilterRule(4, ("-d", _RESOLVER, "-p", "udp", "--dport", "53", "-j", "ACCEPT")), *_rules("none")]
    assert verdict(rules[:1], _RESOLVER, 53, "tcp") == "ACCEPT"
    assert verdict(rules, _RESOLVER, 53, "udp") == "ACCEPT"


@pytest.mark.parametrize(
    "arguments",
    [
        ("-d", "8.8.8.8/32", "-m", "state", "-j", "ACCEPT"),
        ("-d", "8.8.8.8/32", "-j", "REJECT"),
        ("-d", "8.8.8.8/32"),
        ("-d", "8.8.8.8/32", "-j"),
    ],
)
def test_a_rule_the_walk_does_not_read_is_refused(arguments: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="the walk reads no rule"):
        verdict([NetfilterRule(4, arguments)], "8.8.8.8", 443, "tcp")


async def test_a_probe_over_a_rule_it_does_not_read_cannot_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    monkeypatch.chdir(await _a_session(root, "unread", [NetfilterRule(4, ("-o", "lo", "-j", "ACCEPT"))]))
    assert main(["connect", str(root), "8.8.8.8:443"]) == UNANSWERED
    assert "the walk reads no rule" in capsys.readouterr().err


def test_a_list_round_trips_through_the_record_s_field() -> None:
    rules = _rules("egress", allow=(_ALLOWED,), way=(_WAY,))
    assert rules_of_field(rules_field(rules)) == rules


@pytest.mark.parametrize("field", [{"rules": []}, [[5, "-j", "ACCEPT"]], [[4, 1]], [[]], ["rule"]])
def test_a_field_of_another_shape_is_refused(field: object) -> None:
    with pytest.raises(ValueError, match=RULES_FIELD):
        rules_of_field(field)


async def _a_session(root: Path, key: str, rules: list[NetfilterRule] | None) -> Path:
    """The workspace of a compute under ``root`` whose record holds ``rules``, or no list."""
    spec = SandboxSessionSpec(
        image="img", workspace_key=key, durability="ephemeral", home_path="/home/user", ttl_seconds=60
    )
    made = await make_compute_directory(
        compute_parent(str(root)),
        ComputeMarkers.of_session(workspace_key=key, row_id=f"row-{key}", spec=spec),
        end_holder=_no_holder,
        fields={} if rules is None else {RULES_FIELD: rules_field(rules)},
    )
    assert made.scratch is not None
    write_session_facts(
        made.directory,
        SessionFacts(workspace_path=str(made.scratch), fields={"home_path": str(made.directory), "image": "img"}),
    )
    return made.scratch


async def _no_holder(_compute: object) -> None:
    return None


async def test_the_probe_answers_from_its_own_session_s_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    workspace = await _a_session(root, "probed", _rules("none", way=(_WAY,)))
    await _a_session(root, "other", _rules("egress"))
    monkeypatch.chdir(workspace)
    assert main(["connect", str(root), f"{_WAY}:443"]) == REACHED
    assert main(["connect", str(root), "8.8.8.8:443"]) == DROPPED
    assert main(["connect", str(root), "[::1]:80"]) == REACHED
    assert main(["query", str(root), _RESOLVER, "udp"]) == REACHED
    assert main(["query", str(root), "8.8.8.8", "tcp"]) == DROPPED


async def test_a_probe_that_cannot_answer_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    unlisted = await _a_session(root, "unlisted", None)
    monkeypatch.chdir(unlisted)
    assert main(["connect", str(root), "8.8.8.8:443"]) == UNANSWERED
    assert f"holds no {RULES_FIELD}" in capsys.readouterr().err
    monkeypatch.chdir(tmp_path)
    assert main(["connect", str(root), "8.8.8.8:443"]) == UNANSWERED
    assert "0 computes" in capsys.readouterr().err
    assert main(["query", str(root), _RESOLVER, "icmp"]) == UNANSWERED
    assert main(["connect", str(root)]) == UNANSWERED
    assert main(["ping", str(root), "x"]) == UNANSWERED
    assert "usage" in capsys.readouterr().err


async def test_a_resolve_answers_through_the_host_s_resolver_where_the_session_reaches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def resolved(name: str, *_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        assert name == "service.example.test"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.9.8.7", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", resolved)
    root = tmp_path / "root"
    monkeypatch.chdir(await _a_session(root, "resolving", _rules("internal")))
    assert main(["resolve", str(root), "service.example.test"]) == REACHED
    assert capsys.readouterr().out == "10.9.8.7\n"
    monkeypatch.setattr(sandbox_network, "_RESOLV_CONF", tmp_path / "other-resolv.conf")
    (tmp_path / "other-resolv.conf").write_text("nameserver 192.0.2.99\n", encoding="utf-8")
    assert main(["resolve", str(root), "service.example.test"]) == DROPPED
