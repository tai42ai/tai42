"""The probes a fake sandbox session runs: does its rule list reach an endpoint, a resolver, a name, another session?

``python -m tai42_e2e_fixtures.sandbox_probe connect <root> <host:port>``, ``query <root> <resolver>
udp|tcp``, ``resolve <root> <name>`` or ``listen <root>``, run with the session's workspace as its working
directory. It finds the session's compute under the provider's ``root`` by that workspace, walks the rule list its
record holds and exits 0 where the verdict is ``ACCEPT``, 1 where it is ``DROP``, 2 where it cannot
answer. A resolve that reaches one of the host's resolvers looks the name up there, for real. A
session's own address, which ``listen`` prints, is a private one named from its workspace, that no
process of the host listens on: the session reaches every port there, past its rule list, and another
session what its own list accepts.
"""

from __future__ import annotations

import hashlib
import os
import socket
import sys
from ipaddress import ip_network
from pathlib import Path

from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import ComputeRecord, NetfilterRule, list_compute_directories, read_session_facts
from tai42_kit.sandbox.host_compute_record import RECORD_NAME
from tai42_kit.sandbox.host_session_facts import FACTS_NAME

from tai42_e2e_fixtures.sandbox_computes import compute_parent
from tai42_e2e_fixtures.sandbox_network import RULES_FIELD, host_resolvers, rules_of_field, verdict

REACHED = 0
DROPPED = 1
UNANSWERED = 2

# The private network the sessions' own addresses lie in.
_SESSIONS = ip_network("10.112.0.0/12")


class ProbeError(Exception):
    """The probe cannot answer: no compute holds the workspace, or its record holds no rule list."""


def record_of_workspace(root: str, workspace: str) -> ComputeRecord:
    """The record of the one compute under ``root`` whose session works in ``workspace``."""
    found = [
        directory
        for directory in list_compute_directories(compute_parent(root))
        if (directory / FACTS_NAME).is_file()
        and os.path.realpath(read_session_facts(directory).workspace_path) == os.path.realpath(workspace)
    ]
    if len(found) != 1:
        raise ProbeError(f"{len(found)} computes under {root} work in {workspace}")
    return ComputeRecord.model_validate_json(Path(found[0], RECORD_NAME).read_text(encoding="utf-8"))


def _rules_of_workspace(root: str, workspace: str) -> list[NetfilterRule]:
    record = record_of_workspace(root, workspace)
    if RULES_FIELD not in record.fields:
        raise ProbeError(f"the record of the compute working in {workspace} holds no {RULES_FIELD}")
    return rules_of_field(record.fields[RULES_FIELD])


def _exit_of(rules: list[NetfilterRule], address: str, port: int, protocol: str) -> int:
    return REACHED if verdict(rules, address, port, protocol) == "ACCEPT" else DROPPED


def _own_address(workspace: str) -> str:
    named = hashlib.sha256(os.path.realpath(workspace).encode()).digest()
    return str(_SESSIONS[int.from_bytes(named) % _SESSIONS.num_addresses])


def listen(_root: str, workspace: str) -> int:
    """The session's own address, printed."""
    print(_own_address(workspace))
    return REACHED


def connect(root: str, workspace: str, target: str) -> int:
    """A TCP connect to ``target`` (``host:port``, an IPv6 host in brackets)."""
    host, _, port = target.rpartition(":")
    if host == _own_address(workspace):
        return REACHED
    return _exit_of(_rules_of_workspace(root, workspace), host.strip("[]"), int(port), "tcp")


def query(root: str, workspace: str, resolver: str, protocol: str) -> int:
    """A port-53 query to ``resolver`` over ``protocol``."""
    if protocol not in ("udp", "tcp"):
        raise ProbeError(f"a query goes over udp or tcp, not {protocol}")
    return _exit_of(_rules_of_workspace(root, workspace), resolver, 53, protocol)


def resolve(root: str, workspace: str, name: str) -> int:
    """A lookup of ``name`` by the host's resolver, where the session reaches one; each address printed."""
    rules = _rules_of_workspace(root, workspace)
    if not any(verdict(rules, resolver, 53, "udp") == "ACCEPT" for resolver in host_resolvers()):
        return DROPPED
    for address in sorted({str(info[4][0]) for info in socket.getaddrinfo(name, None)}):
        print(address)
    return REACHED


_PROBES = {"connect": (connect, 1), "query": (query, 2), "resolve": (resolve, 1), "listen": (listen, 0)}


def main(argv: list[str]) -> int:
    probe = _PROBES.get(argv[0]) if argv else None
    if probe is None or len(argv) != 2 + probe[1]:
        print("usage: sandbox_probe connect|query|resolve|listen <root> <arguments>", file=sys.stderr)
        return UNANSWERED
    try:
        return probe[0](argv[1], os.getcwd(), *argv[2:])
    except (ProbeError, SandboxError, OSError, ValueError) as exc:
        print(f"sandbox_probe: {exc}", file=sys.stderr)
        return UNANSWERED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
