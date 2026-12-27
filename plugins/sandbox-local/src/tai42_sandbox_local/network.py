"""A session's network, from outside its namespaces: the rule lists, the holder's rule door and pasta.

Pasta is the namespace's one way out, a user-space process that carries its traffic from the host;
the rule lists say what may leave, and the namespace's holder writes them.
"""

from __future__ import annotations

import asyncio
import errno
import os
import uuid
from collections.abc import Callable, Sequence
from ipaddress import ip_network
from pathlib import Path

from tai42_contract.sandbox import SandboxError, SandboxNetwork
from tai42_kit.sandbox import HostProcess, run_host_process
from tai42_kit.sandbox.network import ReachPolicy, tier_rules

from tai42_sandbox_local.computes import holder_gone
from tai42_sandbox_local.holder import RESULT_FIFO, RULES_FIFO, RuleAnswer, RuleLists

# The one nameserver a session knows: an address of the documentation range, so no host's, which
# pasta answers from the host's own resolver.
RESOLVER = "192.0.2.53"

# How long a holder may take to apply a rule list and pasta to attach: each is local work of an instant.
ANSWER_SECONDS = 30.0
PASTA_SECONDS = 30.0
_PASTA_OUTPUT_BYTES = 64 * 1024

_READ_BYTES = 64 * 1024


def rule_lists(
    tier: SandboxNetwork, *, way_hosts: Sequence[str], internal_cidrs: Sequence[str], reach: ReachPolicy
) -> RuleLists:
    """The whole rule list of a namespace of ``tier`` under ``reach``, ``way_hosts`` the session's own addresses."""
    # The link's own address resolution leaves by the same chain over IPv6: without it no address
    # the rules let through has a way out. It ends at pasta.
    bodies = {
        4: ["-o lo -j ACCEPT"],
        6: ["-o lo -j ACCEPT", "-p ipv6-icmp --icmpv6-type neighbour-solicitation -j ACCEPT"],
    }
    for address in way_hosts:
        network = ip_network(address)
        bodies[network.version].append(f"-d {network} -j ACCEPT")
    for rule in tier_rules(tier, [RESOLVER], internal_cidrs, reach.public_reach, reach.engine_host_addresses):
        bodies[rule.ip_version].append(" ".join(rule.arguments))
    return RuleLists(v4=_filter_table(bodies[4]), v6=_filter_table(bodies[6]))


def _filter_table(bodies: Sequence[str]) -> str:
    chains = [f":{chain} ACCEPT [0:0]" for chain in ("INPUT", "FORWARD", "OUTPUT")]
    return "\n".join(["*filter", *chains, *(f"-A OUTPUT {body}" for body in bodies), "COMMIT", ""])


def make_rule_door(compute_directory: Path) -> None:
    """Make the two fifos a holder opens in its ``compute_directory`` as it starts."""
    for name in (RULES_FIFO, RESULT_FIFO):
        try:
            os.mkfifo(compute_directory / name)
        except OSError as exc:
            raise SandboxError(f"the fifo {compute_directory / name} cannot be made: {exc}") from exc


async def write_rule_lists(compute_directory: Path, lists: RuleLists, *, owner: str) -> None:
    """Have the holder of ``compute_directory`` replace its namespace's rules with ``lists``.

    ``owner`` names whose namespace it is, in the words a failure names it by.

    One writer at a time, whichever process it is in: the caller holds the host's lock. Raises
    :class:`SandboxError` where the holder is gone, refuses the lists or does not answer.
    """
    request_id = uuid.uuid4().hex
    rules = _open_fifo(compute_directory, RULES_FIFO, os.O_WRONLY, owner)
    try:
        result = _open_fifo(compute_directory, RESULT_FIFO, os.O_RDONLY, owner)
        try:
            async with asyncio.timeout(ANSWER_SECONDS):
                await _write(rules, lists.request(request_id))
                answer = await _read_answer(result, request_id)
        finally:
            os.close(result)
    except (BrokenPipeError, EOFError) as exc:
        raise holder_gone(owner) from exc
    except TimeoutError as exc:
        raise SandboxError(f"the namespace holder of {owner} did not answer within {ANSWER_SECONDS:g} s") from exc
    finally:
        os.close(rules)
    if answer.error is not None:
        raise SandboxError(f"the namespace holder of {owner} could not apply the rules: {answer.error}")


def _open_fifo(compute_directory: Path, name: str, way: int, owner: str) -> int:
    try:
        return os.open(compute_directory / name, way | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        # A fifo no process reads answers ENXIO to a writer; a directory removed has none.
        if exc.errno in (errno.ENXIO, errno.ENOENT):
            raise holder_gone(owner) from exc
        raise SandboxError(f"the fifo {compute_directory / name} cannot be opened: {exc}") from exc


async def _write(fifo: int, data: bytes) -> None:
    loop = asyncio.get_running_loop()
    while data:
        try:
            data = data[os.write(fifo, data) :]
        except BlockingIOError:
            await _until_ready(fifo, loop.add_writer, loop.remove_writer)


async def _read_answer(fifo: int, request_id: str) -> RuleAnswer:
    """The answer to ``request_id``, past every one a writer that stopped left unread."""
    loop = asyncio.get_running_loop()
    unfinished = b""
    while True:
        try:
            read = os.read(fifo, _READ_BYTES)
        except BlockingIOError:
            await _until_ready(fifo, loop.add_reader, loop.remove_reader)
            continue
        if not read:
            raise EOFError
        *lines, unfinished = (unfinished + read).split(b"\n")
        for answer in map(RuleAnswer.of_line, lines):
            if answer.request_id == request_id:
                return answer


async def _until_ready(
    fifo: int, watch: Callable[[int, Callable[[], None]], None], unwatch: Callable[[int], bool]
) -> None:
    ready = asyncio.Event()
    watch(fifo, ready.set)
    try:
        await ready.wait()
    finally:
        unwatch(fifo)


def pasta_argv(pasta: str, holder_pid: int) -> list[str]:
    """The command that gives the namespaces of ``holder_pid`` a network, ``pasta`` the tool's path.

    By its defaults pasta joins the namespace's loopback and its gateway address to the host's
    loopback, and binds on the host the ports a session listens on; here it does none of these.
    Started as root it also becomes ``nobody``, who cannot open the namespaces of a root's process.
    """
    kept_user = ["--runas", f"{os.geteuid()}:{os.getegid()}"] if os.geteuid() == 0 else []
    closed = [word for way in ("--tcp-ports", "--udp-ports", "--tcp-ns", "--udp-ns") for word in (way, "none")]
    return [pasta, *kept_user, "--config-net", "--dns-forward", RESOLVER, *closed, "--no-map-gw", str(holder_pid)]


async def attach_pasta(pasta: str, holder_pid: int) -> None:
    """Attach pasta to the namespaces of the standing holder ``holder_pid``; it ends with them.

    Returns once the namespace's address and routes are set.
    """
    process = await HostProcess.spawn(pasta_argv(pasta, holder_pid), cwd="/", env={}, stdin=False)
    ended = await run_host_process(
        process, stdin=None, timeout_seconds=PASTA_SECONDS, output_max_bytes=_PASTA_OUTPUT_BYTES
    )
    if ended.exit_code != 0:
        raise SandboxError(f"pasta ended with {ended.exit_code}: {ended.stderr.strip()}")
