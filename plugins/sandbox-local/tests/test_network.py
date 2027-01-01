"""A session's network from outside: the rule lists, the door's client and pasta's attachment."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from ipaddress import ip_network
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError, SandboxNetwork
from tai42_kit.sandbox.network import PRIVATE_RANGES, ReachEntry, ReachPolicy

from tai42_sandbox_local import network
from tai42_sandbox_local.holder import RuleAnswer, RuleLists
from tai42_sandbox_local.network import attach_pasta, make_rule_door, pasta_argv, rule_lists, write_rule_lists

_REACH = ReachPolicy(
    allow_list=(
        ReachEntry("198.51.100.0/24", (ip_network("198.51.100.0/24"),)),
        ReachEntry("gone.example", error="gone.example does not resolve"),
    ),
    engine_hosts=(ReachEntry("engine.example", (ip_network("203.0.113.7"), ip_network("2001:db8::7"))),),
    unread_kinds=(),
)
_HEAD = ["*filter", ":INPUT ACCEPT [0:0]", ":FORWARD ACCEPT [0:0]", ":OUTPUT ACCEPT [0:0]"]
_V4 = [
    "-o lo -j ACCEPT",
    "-d 198.51.100.9/32 -j ACCEPT",
    "-d 192.0.2.53 -p udp --dport 53 -j ACCEPT",
    "-d 192.0.2.53 -p tcp --dport 53 -j ACCEPT",
    "-d 203.0.113.7/32 -j ACCEPT",
]
_V6 = [
    "-o lo -j ACCEPT",
    "-p ipv6-icmp --icmpv6-type neighbour-solicitation -j ACCEPT",
    "-d 2001:db8::9/128 -j ACCEPT",
    "-d 2001:db8::7/128 -j ACCEPT",
]


def _drops(version: int) -> list[str]:
    return [f"-d {private} -j DROP" for private in PRIVATE_RANGES if private.version == version]


@pytest.mark.parametrize(
    ("tier", "v4", "v6"),
    [
        ("none", ["-j DROP"], ["-j DROP"]),
        ("internal", ["-d 10.1.0.0/16 -j ACCEPT", "-j DROP"], ["-j DROP"]),
        ("egress", [*_drops(4), "-d 198.51.100.0/24 -j ACCEPT", "-j DROP"], [*_drops(6), "-j DROP"]),
    ],
)
def test_a_tiers_lists_are_whole_tables_in_order(tier: SandboxNetwork, v4: list[str], v6: list[str]) -> None:
    lists = rule_lists(
        tier,
        way_hosts=("198.51.100.9", "2001:db8::9/128"),
        internal_cidrs=("10.1.0.0/16",),
        reach=_REACH,
    )
    for text, rules in ((lists.v4, [*_V4, *v4]), (lists.v6, [*_V6, *v6])):
        assert text == "\n".join([*_HEAD, *(f"-A OUTPUT {rule}" for rule in rules), "COMMIT", ""])


def test_an_empty_allow_list_reaches_everything_public() -> None:
    reach = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())
    lists = rule_lists("egress", way_hosts=(), internal_cidrs=(), reach=reach)
    for text in (lists.v4, lists.v6):
        assert text.endswith("-j DROP\n-A OUTPUT -j ACCEPT\nCOMMIT\n")


_LISTS = RuleLists("v4", "v6")

# Whose namespace the door serves, in the words a failure names it by.
_OWNER = "session sbx-ws"


@pytest.fixture
def door(tmp_path: Path) -> Path:
    make_rule_door(tmp_path)
    return tmp_path


def test_a_door_is_two_fifos(door: Path) -> None:
    assert sorted((path.name, path.is_fifo()) for path in door.iterdir()) == [("result", True), ("rules", True)]
    with pytest.raises(SandboxError, match="rules cannot be made"):
        make_rule_door(door)


async def test_a_door_no_holder_reads_is_a_holder_gone(door: Path) -> None:
    with pytest.raises(SandboxError) as failed:
        await write_rule_lists(door, _LISTS, owner=_OWNER)
    assert str(failed.value) == f"the namespace holder of {_OWNER} is gone"


async def test_a_door_removed_is_a_holder_gone(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="is gone"):
        await write_rule_lists(tmp_path / "removed", _LISTS, owner=_OWNER)


async def test_a_door_that_cannot_be_opened_is_its_own_error(tmp_path: Path) -> None:
    (tmp_path / "rules").symlink_to("rules")
    with pytest.raises(SandboxError, match=r"rules cannot be opened: .*symbolic links"):
        await write_rule_lists(tmp_path, _LISTS, owner=_OWNER)


@asynccontextmanager
async def _answering(door: Path, act: Callable[[int, int], None]) -> AsyncIterator[None]:
    """A peer that holds the door as a holder does and runs ``act`` once a request reaches it."""
    descriptors = [os.open(door / name, os.O_RDWR | os.O_NONBLOCK) for name in ("rules", "result")]
    loop = asyncio.get_running_loop()

    def met() -> None:
        loop.remove_reader(descriptors[0])
        act(*descriptors)

    loop.add_reader(descriptors[0], met)
    try:
        yield
    finally:
        loop.remove_reader(descriptors[0])
        for descriptor in descriptors:
            try:
                os.close(descriptor)
            except OSError:
                continue


def _open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


async def test_a_holder_that_ends_before_it_answers_is_gone(door: Path) -> None:
    def end(rules: int, result: int) -> None:
        os.close(rules)
        os.close(result)

    async with _answering(door, end):
        with pytest.raises(SandboxError, match="is gone"):
            await write_rule_lists(door, _LISTS, owner=_OWNER)


async def test_a_holder_that_ends_while_the_lists_are_written_is_gone(door: Path) -> None:
    def end(rules: int, result: int) -> None:
        os.close(rules)
        os.close(result)

    async with _answering(door, end):
        with pytest.raises(SandboxError, match="is gone"):
            await write_rule_lists(door, RuleLists("x" * 1_000_000, ""), owner=_OWNER)


async def test_a_holder_that_never_answers_is_not_waited_for_for_ever(
    door: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(network, "ANSWER_SECONDS", 0.05)
    async with _answering(door, lambda rules, result: None):
        before = _open_descriptors()
        with pytest.raises(SandboxError, match=r"did not answer within 0\.05 s"):
            await write_rule_lists(door, _LISTS, owner=_OWNER)
        assert _open_descriptors() == before


async def test_a_cancelled_write_is_cancelled_and_lets_the_door_go(door: Path) -> None:
    async with _answering(door, lambda rules, result: None):
        before = _open_descriptors()
        writing = asyncio.create_task(write_rule_lists(door, _LISTS, owner=_OWNER))
        await asyncio.sleep(0.05)
        writing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writing
        assert _open_descriptors() == before


async def test_an_answer_in_pieces_after_a_strangers_is_read_whole(door: Path) -> None:
    loop = asyncio.get_running_loop()

    def answer(rules: int, result: int) -> None:
        request = os.read(rules, 4096).split(b'"id": "')[1].split(b'"')[0].decode()
        line = RuleAnswer("stranger", "not this one").line() + RuleAnswer(request, "its own").line()
        os.write(result, line[:-5])
        loop.call_later(0.02, os.write, result, line[-5:])

    async with _answering(door, answer):
        with pytest.raises(SandboxError, match="could not apply the rules: its own"):
            await write_rule_lists(door, _LISTS, owner=_OWNER)


@pytest.mark.parametrize(("uid", "kept_user"), [(0, ("--runas", "0:0")), (1000, ())], ids=["root", "another-user"])
def test_pasta_joins_nothing_of_the_namespace_to_the_hosts_loopback_and_stays_the_server_s_user(
    monkeypatch: pytest.MonkeyPatch, uid: int, kept_user: tuple[str, ...]
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    monkeypatch.setattr(os, "getegid", lambda: uid)
    assert pasta_argv("/usr/bin/pasta", 42) == [
        *("/usr/bin/pasta", *kept_user, "--config-net", "--dns-forward", "192.0.2.53"),
        *("--tcp-ports", "none", "--udp-ports", "none", "--tcp-ns", "none", "--udp-ns", "none"),
        *("--no-map-gw", "42"),
    ]


def _pasta(directory: Path, body: str) -> str:
    path = directory / "pasta"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


async def test_pasta_is_attached_to_the_holder_it_is_given(tmp_path: Path) -> None:
    kept = tmp_path / "argv"
    await attach_pasta(_pasta(tmp_path, f'echo "$@" > {kept}'), 42)
    assert kept.read_text().split() == pasta_argv("", 42)[1:]


async def test_pasta_that_fails_is_raised_with_what_it_wrote(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match=r"^pasta ended with 1: No such process$"):
        await attach_pasta(_pasta(tmp_path, "echo 'No such process' >&2; exit 1"), 42)
