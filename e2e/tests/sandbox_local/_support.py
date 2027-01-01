"""The local sandbox provider live on this host: its sessions, what they reach and how a test reads it.

The provider runs in this pytest process, its ledger on the job's Redis (``TAI_E2E_REDIS_URL``), as a
deployment configures it through the ``TAI_SANDBOX_`` env. The provider registers itself on ``tai42_app`` as
its module is imported, so a stub app is bound for that import alone.

The host allows unprivileged user namespaces and carries the provider's host tools. Its resolver, the first
nameserver of its ``/etc/resolv.conf``, answers over UDP and TCP and names :data:`PRIVATE_LISTENER_NAME` as a
private address of the host's own off its default route; the host holds the public addresses of
:data:`PUBLIC_ADDRESSES`. A session's command reaches an address of the host through
pasta as it reaches any other, so a listener the test starts there stands for a host of the network.
"""

from __future__ import annotations

import contextlib
import os
import socket
import socketserver
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tai42_contract.sandbox import ExecResult, SandboxDurability, SandboxNetwork, SandboxSession, SandboxSessionSpec
from tai42_kit.sandbox import Endpoint, NetworkProbe
from tai42_kit.sandbox.ledger import SessionRow
from tai42_sandbox_local.network import RESOLVER

from tai42_e2e.settings import HarnessSettings
from tai42_e2e_fixtures.platform_resolving import platform_resolving
from tai42_e2e_fixtures.sandbox_registration import sandbox_registration_taken

with sandbox_registration_taken():
    from tai42_sandbox_local.provider import LocalSandbox

os.environ.setdefault("TAI_SANDBOX_REDIS_URL", HarnessSettings().redis_url)

# The name the host's resolver answers with a private address of its own, off its default route.
PRIVATE_LISTENER_NAME = "sandbox-local-listener"

# Public addresses the host holds: a public host that answers, the allow-list's two hosts, an engine host
# and a way host.
PUBLIC_ADDRESSES = {
    "public_host": "198.51.100.9",
    "allow_host": "198.51.100.10",
    "deny_host": "198.51.100.11",
    "engine_host": "198.51.100.12",
    "way_host": "198.51.100.13",
}

# The home every session names: a path the host does not have.
SESSION_HOME = "/home/sandbox-user/session"

# The port a probe of the session's own loopback listens on and dials.
_LOOPBACK_PORT = 9000

# The bound of one dial or one query, under the probe's own bound.
_DIAL_SECONDS = 3

# A dial reaches its endpoint when the connection opens; a dial of the session's loopback opens the
# listener there first.
_CONNECT = f"""\
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
if host == "127.0.0.1":
    listening = socket.create_server((host, port))
socket.create_connection((host, port), {_DIAL_SECONDS}).close()
"""

# One query for ``invalid.`` of type A; a resolver reached answers it, whatever its answer. Over TCP a
# query is preceded by its length.
_QUERY = f"""\
import socket, sys
query = bytes.fromhex("123401000001000000000000") + b"\\x07invalid\\x00\\x00\\x01\\x00\\x01"
if sys.argv[2] == "udp":
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout({_DIAL_SECONDS})
    s.sendto(query, (sys.argv[1], 53))
    assert s.recv(512)
else:
    s = socket.create_connection((sys.argv[1], 53), {_DIAL_SECONDS})
    s.settimeout({_DIAL_SECONDS})
    s.sendall(len(query).to_bytes(2, "big") + query)
    assert s.recv(512)
"""

# A lookup of an A record through the session's own resolver, each address answered printed on a line.
_RESOLVE = f"""\
import socket, sys
resolver = next(line.split()[1] for line in open("/etc/resolv.conf") if line.startswith("nameserver"))
name = sys.argv[1].rstrip(".")
query = bytes.fromhex("abcd01000001000000000000")
query += b"".join(bytes([len(label)]) + label.encode() for label in name.split(".")) + b"\\x00\\x00\\x01\\x00\\x01"
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout({_DIAL_SECONDS})
s.sendto(query, (resolver, 53))
answer = s.recv(4096)
count, at = int.from_bytes(answer[6:8], "big"), len(query)
for _ in range(count):
    while answer[at] and answer[at] < 192:
        at += answer[at] + 1
    at += 2 if answer[at] else 1
    kind, length = int.from_bytes(answer[at:at + 2], "big"), int.from_bytes(answer[at + 8:at + 10], "big")
    if kind == 1:
        print(socket.inet_ntoa(answer[at + 10:at + 14]))
    at += 10 + length
"""


# A listener at the address the session sends from, in a process that outlives the command and holds none of its
# output; the address is printed once it listens. Connecting a datagram socket picks that address and sends nothing.
_LISTEN = f"""\
import os, socket, sys
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sending:
    sending.connect(("{RESOLVER}", 53))
    address = sending.getsockname()[0]
listening = socket.create_server((address, int(sys.argv[1])))
if os.fork():
    print(address)
    sys.exit()
null = os.open(os.devnull, os.O_RDWR)
for output in range(3):
    os.dup2(null, output)
while True:
    listening.accept()[0].close()
"""


def python_argv(code: str, *arguments: str) -> list[str]:
    """``code`` run with ``arguments`` by this process's interpreter, which a session reads on the host."""
    return [sys.executable, "-c", code, *arguments]


@dataclass(frozen=True)
class Coordinates:
    """Where the probes dial: the private listener, by its address and the name the host's resolver gives it, and
    an endpoint listening on each public address."""

    private_listener: Endpoint
    public: dict[str, Endpoint]

    @property
    def internal_cidr(self) -> str:
        """The deployment's private network: the private listener's address alone."""
        return f"{self.private_listener.host}/32"

    def network_probe(self) -> NetworkProbe:
        """The suite's probes from inside a session, through this process's interpreter, and these coordinates."""
        return NetworkProbe(
            connect=lambda endpoint: python_argv(_CONNECT, endpoint.host, str(endpoint.port)),
            query=lambda resolver, protocol: python_argv(_QUERY, resolver, protocol),
            resolve=lambda name: python_argv(_RESOLVE, name),
            listen=lambda port: python_argv(_LISTEN, str(port)),
            timeout_seconds=_DIAL_SECONDS + 2,
            loopback=Endpoint("127.0.0.1", _LOOPBACK_PORT),
            resolver=RESOLVER,
            private_listener=self.private_listener,
            public_host=self.public["public_host"],
            public_resolver=self.public["public_host"].host,
            service_name=PRIVATE_LISTENER_NAME,
            service_address=self.private_listener.host,
            allow_host=self.public["allow_host"],
            deny_host=self.public["deny_host"],
            engine_host=self.public["engine_host"],
            way_host=self.public["way_host"],
            resolving=lambda name, address: platform_resolving({name: address}),
        )


@contextlib.contextmanager
def listening_coordinates() -> Iterator[Coordinates]:
    """A listener on the private address the host's resolver names and on each public address, for the block."""
    private = socket.gethostbyname(PRIVATE_LISTENER_NAME)
    with contextlib.ExitStack() as stack:
        listener = stack.enter_context(_listener(private))
        public = {name: stack.enter_context(_listener(address)) for name, address in PUBLIC_ADDRESSES.items()}
        yield Coordinates(private_listener=listener, public=public)


class _Accepting(socketserver.ThreadingTCPServer):
    daemon_threads = True


class _Closing(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        """Accept and close: a dial reaches the listener when its connection opens."""


@contextlib.contextmanager
def _listener(address: str) -> Iterator[Endpoint]:
    """A TCP listener on ``address`` at a port of the host's choosing, for the block; an address the host does
    not hold raises."""
    server = _Accepting((address, 0), _Closing)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Endpoint(address, server.server_address[1])
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def session_spec(
    workspace_key: str,
    *,
    network: SandboxNetwork = "none",
    durability: SandboxDurability = "ephemeral",
    **fields: object,
) -> SandboxSessionSpec:
    """A session of the host on ``workspace_key``, its home :data:`SESSION_HOME`."""
    return SandboxSessionSpec.model_validate(
        {
            "image": "host",
            "workspace_key": workspace_key,
            "durability": durability,
            "network": network,
            "isolation": "none",
            "home_path": SESSION_HOME,
            "ttl_seconds": 300,
            **fields,
        }
    )


async def run(session: SandboxSession, *argv: str, stdin: bytes | None = None) -> ExecResult:
    """``argv`` run to its end in ``session``."""
    return await session.exec(list(argv), stdin=stdin, timeout_seconds=60)


async def shell(session: SandboxSession, script: str) -> ExecResult:
    """``script`` run to its end by ``sh`` in ``session``."""
    return await run(session, "sh", "-c", script)


async def reaches(session: SandboxSession, endpoint: Endpoint) -> bool:
    """Whether a dial from inside ``session`` opens a connection to ``endpoint``."""
    return (await run(session, *python_argv(_CONNECT, endpoint.host, str(endpoint.port)))).exit_code == 0


def compute_directory(row: SessionRow) -> Path:
    """The compute directory the row names."""
    assert row.provider_ref is not None, f"the row {row.id} names no compute"
    return Path(str(row.provider_ref["dir"]))


def holder_pid(row: SessionRow) -> int:
    """The host pid of the namespace holder the row's compute records."""
    assert row.provider_ref is not None, f"the row {row.id} names no compute"
    return int(row.provider_ref["holder_pid"])


__all__ = [
    "PRIVATE_LISTENER_NAME",
    "PUBLIC_ADDRESSES",
    "SESSION_HOME",
    "Coordinates",
    "LocalSandbox",
    "compute_directory",
    "holder_pid",
    "listening_coordinates",
    "python_argv",
    "reaches",
    "run",
    "session_spec",
    "shell",
]
