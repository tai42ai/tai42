"""The local provider's namespace holder on a real host: the namespaces, the session's root, the tiers and their end.

Each test starts a holder as the provider does and runs commands in its namespaces as a session's are
run. The host allows unprivileged user namespaces, carries the provider's host tools, and has a
private address beside the one of its default route.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from ipaddress import ip_network
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError, SandboxNetwork
from tai42_kit.process_testing import process_has_ended
from tai42_kit.sandbox import ComputeHolder
from tai42_kit.sandbox.host_compute_record import current_boot_id
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_sandbox_local.computes import RecordedHolder
from tai42_sandbox_local.holder import KEEP, READY, HolderPlan, RuleLists, holder_argv, holder_pid
from tai42_sandbox_local.host_tools import HostTools, find_host_tools
from tai42_sandbox_local.namespace_entry import NamespaceEntry
from tai42_sandbox_local.network import RESOLVER, attach_pasta, make_rule_door, rule_lists, write_rule_lists
from tai42_sandbox_local.session_root import WORKSPACE_MOUNT, DiskMount, RootPlan

from tai42_e2e.waiting import wait_for

pytestmark = pytest.mark.backendless

_EVERYTHING_PUBLIC = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())

# Whose namespace the holder holds, in the words a failure names it by.
_OWNER = "session sbx-holder"


@dataclass
class _Host:
    """A provider root with one session's disks, a prepared directory and another session's directory in it."""

    root: Path
    home_path: str
    tools: HostTools = field(default_factory=lambda: find_host_tools("none"))

    def __post_init__(self) -> None:
        for name in ("workspace", "home", "other", "prepared"):
            (self.root / name).mkdir(parents=True)
        (self.root / "prepared" / "tool").write_text("prepared")
        self.compute = self.root / ".tai-sandbox" / "key.0"
        (self.compute / "root").mkdir(parents=True)
        make_rule_door(self.compute)

    def plan(self) -> HolderPlan:
        prepared = str(self.root / "prepared")
        return HolderPlan(
            compute_directory=str(self.compute),
            root=RootPlan(
                mount_point=str(self.compute / "root"),
                hidden=str(self.root),
                disks=(
                    DiskMount(str(self.root / "workspace"), WORKSPACE_MOUNT),
                    DiskMount(str(self.root / "home"), self.home_path),
                    DiskMount(prepared, prepared, read_only=True),
                ),
                resolver=RESOLVER,
            ),
            ip=self.tools.ip,
            pivot_root=self.tools.pivot_root,
            iptables_restore=self.tools.iptables_restore,
            ip6tables_restore=self.tools.ip6tables_restore,
        )


@dataclass
class _Held:
    """A holder that reported ready, with the process it was started as."""

    host: _Host
    started: asyncio.subprocess.Process
    pid: int

    @property
    def entry(self) -> NamespaceEntry:
        """The way into the holder's namespaces a session's command takes."""
        holder = RecordedHolder(process=ComputeHolder.of_process(self.pid), boot_id=current_boot_id())
        tools = self.host.tools
        return NamespaceEntry(
            owner=f"session {self.host.compute}", holder=holder, nsenter=tools.nsenter, setpriv=tools.setpriv
        )

    @contextlib.contextmanager
    def command(self, *argv: str) -> Iterator[tuple[list[str], tuple[int, ...]]]:
        """``argv`` as a session's command enters the namespaces, and the descriptors it is started with."""
        entry = self.entry
        with entry.opened() as namespaces:
            yield entry.command(namespaces, cwd=WORKSPACE_MOUNT, argv=argv), namespaces.descriptors

    def run(self, *argv: str) -> subprocess.CompletedProcess[str]:
        with self.command(*argv) as (command, descriptors):
            return subprocess.run(
                command, pass_fds=descriptors, capture_output=True, text=True, timeout=30, check=False
            )

    def python(self, code: str) -> str:
        ended = self.run(sys.executable, "-c", code)
        assert ended.returncode == 0, ended.stderr
        return ended.stdout.strip()

    def connects(self, address: str, port: int) -> bool:
        code = f"import socket; socket.create_connection(({address!r}, {port}), 3).close()"
        return self.run(sys.executable, "-c", code).returncode == 0

    async def confine(
        self, tier: SandboxNetwork, *, cidrs: tuple[str, ...] = (), reach: ReachPolicy = _EVERYTHING_PUBLIC
    ) -> None:
        await write_rule_lists(
            self.host.compute, rule_lists(tier, way_hosts=(), internal_cidrs=cidrs, reach=reach), owner=_OWNER
        )


@contextlib.asynccontextmanager
async def _started(plan: HolderPlan, tools: HostTools) -> AsyncIterator[tuple[asyncio.subprocess.Process, str]]:
    """A holder of ``plan`` and the line it reported."""
    pipe = asyncio.subprocess.PIPE
    started = await asyncio.create_subprocess_exec(
        *holder_argv(tools.unshare, plan), cwd="/", env={}, stdin=pipe, stdout=pipe, start_new_session=True
    )
    assert started.stdout is not None
    try:
        yield started, (await asyncio.wait_for(started.stdout.readline(), 30)).decode().strip()
    finally:
        with contextlib.suppress(ProcessLookupError):
            started.kill()
        await started.wait()


@contextlib.asynccontextmanager
async def _held(host: _Host) -> AsyncIterator[_Held]:
    """A kept holder with pasta attached and the rules of the ``none`` tier."""
    async with _started(host.plan(), host.tools) as (started, report):
        assert report == READY
        held = _Held(host, started, holder_pid(started.pid))
        assert started.stdin is not None
        started.stdin.write(f"{KEEP}\n".encode())
        await started.stdin.drain()
        started.stdin.close()
        await attach_pasta(host.tools.pasta, held.pid)
        await held.confine("none")
        yield held


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path / "root", "/home/no-such-user/session")


def _ip_json(tools: HostTools, *arguments: str) -> list[dict]:
    return json.loads(subprocess.run([tools.ip, "-j", *arguments], capture_output=True, check=True).stdout)


@contextlib.contextmanager
def _listener(address: str) -> Iterator[int]:
    server = http.server.ThreadingHTTPServer((address, 0), http.server.BaseHTTPRequestHandler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture
def private_address(host: _Host) -> str:
    """An address of the host a namespace reaches only over its network: not the one pasta gives the namespace."""
    default = {route["dev"] for route in _ip_json(host.tools, "-4", "route", "show", "default")}
    addresses = [
        entry["local"]
        for link in _ip_json(host.tools, "-4", "addr")
        if link["ifname"] not in {"lo", *default}
        for entry in link["addr_info"]
        if ip_network(entry["local"]).is_private
    ]
    assert addresses, "the host has no private address beside the one of its default route"
    return addresses[0]


async def test_the_disks_stand_at_their_places_and_the_rest_of_the_provider_root_is_hidden(host: _Host) -> None:
    async with _held(host) as held:
        assert held.run("sh", "-c", "echo w > /workspace/file && echo h > /home/no-such-user/session/file").stderr == ""
        assert held.run("pwd").stdout.strip() == "/workspace"
        assert held.run("ls", "-A", str(host.root)).stdout.split() == ["prepared"]
        prepared = host.root / "prepared"
        assert held.run("cat", str(prepared / "tool")).stdout == "prepared"
        assert "Read-only file system" in held.run("touch", str(prepared / "new")).stderr
        assert held.run("cat", "/etc/resolv.conf").stdout == f"nameserver {RESOLVER}\n"
        with tempfile.NamedTemporaryFile(dir="/tmp") as of_the_host:
            assert held.run("cat", of_the_host.name).returncode != 0
        assert held.run("ls", "/usr").stdout.split() == sorted(os.listdir("/usr"))
    for name, content in (("workspace", "w\n"), ("home", "h\n")):
        written = host.root / name / "file"
        assert written.read_text() == content
        assert (written.stat().st_uid, written.stat().st_gid) == (os.getuid(), os.getgid())
    assert not Path("/home/no-such-user").exists()
    assert list((host.compute / "root").iterdir()) == []


async def test_a_home_path_the_host_has_is_covered(tmp_path: Path) -> None:
    taken = tmp_path / "taken"
    taken.mkdir()
    (taken / "host-file").write_text("the host's")
    async with _held(_Host(tmp_path / "root", str(taken))) as held:
        assert held.run("ls", "-A", str(taken)).stdout == ""
        assert held.run("touch", str(taken / "own")).returncode == 0
    assert [path.name for path in taken.iterdir()] == ["host-file"]


async def test_a_command_sees_the_sessions_processes_alone_and_holds_no_capability(host: _Host) -> None:
    async with _held(host) as held:
        processes = held.python("import os; print(sorted(int(n) for n in os.listdir('/proc') if n.isdigit()))")
        assert json.loads(processes)[0] == 1
        assert len(json.loads(processes)) == 2
        status = held.run("cat", "/proc/self/status").stdout
        sets = {line.split()[0]: int(line.split()[1], 16) for line in status.splitlines() if line.startswith("Cap")}
        assert [sets[f"Cap{name}:"] for name in ("Inh", "Prm", "Eff", "Amb")] == [0, 0, 0, 0]
        assert held.run("id", "-u").stdout.strip() == str(os.getuid())
        for attempt in (
            (host.tools.iptables_restore.removesuffix("-restore"), "-F"),
            ("mount", "-t", "tmpfs", "tmpfs", "/mnt"),
            ("umount", "/workspace"),
            (host.tools.ip, "link", "set", "lo", "down"),
            ("ls", "/proc/1/root/"),
            ("cat", "/proc/1/environ"),
            *(("sh", "-c", f": <> /proc/1/fd/{descriptor}") for descriptor in os.listdir(f"/proc/{held.pid}/fd")),
        ):
            refused = held.run(*attempt).stderr
            assert any(word in refused for word in ("denied", "permitted", "must be superuser")), (attempt, refused)
        held.run("sh", "-c", "kill -KILL 1; kill -INT 1; kill -TERM 1; kill -STOP 1")
        await held.confine("none")


async def test_each_tier_reaches_its_own_side_and_a_rewrite_reaches_a_running_namespace(
    host: _Host, private_address: str
) -> None:
    ask = (
        "import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(10);"
        "s.sendto(bytes.fromhex('abcd01000001000000000000') + b'\\x09localhost\\x00\\x00\\x01\\x00\\x01',"
        f"({RESOLVER!r}, 53)); print(s.recv(512)[:2].hex())"
    )
    with _listener(private_address) as port, _listener("127.0.0.1") as loopback_port:
        async with _held(host) as held:
            gateway = json.loads(held.run(host.tools.ip, "-j", "-4", "route", "show", "default").stdout)[0]["gateway"]
            engine = ReachPolicy((), (ReachEntry("engine", (ip_network(private_address),)),), ())
            cases: tuple[tuple[SandboxNetwork, tuple[str, ...], ReachPolicy, bool], ...] = (
                ("none", (), _EVERYTHING_PUBLIC, False),
                ("none", (), engine, True),
                ("internal", (f"{private_address}/32",), _EVERYTHING_PUBLIC, True),
                ("egress", (), _EVERYTHING_PUBLIC, False),
                ("egress", (), engine, True),
            )
            for tier, cidrs, reach, reached in cases:
                await held.confine(tier, cidrs=cidrs, reach=reach)
                assert held.python(ask) == "abcd", tier
                assert held.connects(private_address, port) is reached, (tier, reach)
                assert not held.connects("127.0.0.1", loopback_port), tier
            # Every address let through: the host's own loopback is still out of reach.
            await held.confine("internal", cidrs=("0.0.0.0/0",))
            assert not held.connects(gateway, loopback_port)


async def test_a_port_a_session_listens_on_is_its_own(host: _Host) -> None:
    listen = (
        "import socket; s = socket.create_server(('127.0.0.1', 0)); p = s.getsockname()[1];"
        "socket.create_connection(('127.0.0.1', p), 3); print(p, flush=True); input()"
    )
    async with _held(host) as held:
        with (
            held.command(sys.executable, "-c", listen) as (command, descriptors),
            subprocess.Popen(
                command, pass_fds=descriptors, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
            ) as listening,
        ):
            assert listening.stdout is not None
            port = int(listening.stdout.readline())
            with pytest.raises(ConnectionRefusedError):
                await asyncio.open_connection("127.0.0.1", port)


async def test_lists_the_namespace_refuses_are_answered_and_the_rules_stand(host: _Host, private_address: str) -> None:
    with _listener(private_address) as port:
        async with _held(host) as held:
            await held.confine("internal", cidrs=(f"{private_address}/32",))
            with pytest.raises(SandboxError, match=r"could not apply the rules: .*iptables"):
                await write_rule_lists(
                    host.compute, RuleLists("*filter\n-A NOWHERE -j DROP\nCOMMIT\n", ""), owner=_OWNER
                )
            assert held.connects(private_address, port)


async def test_the_holder_reaps_what_a_command_leaves_behind(host: _Host) -> None:
    processes = "import os; print(sum(name.isdigit() for name in os.listdir('/proc')))"
    async with _held(host) as held:
        assert held.run("sh", "-c", "for n in 1 2 3; do (sleep 1 >/dev/null 2>&1 &) ; done").returncode == 0
        assert held.python(processes) == "5"
        # The holder and the reader: a process that ended and is not reaped is listed still.
        wait_for(lambda: held.python(processes) == "2", deadline=15, message="a process was left unreaped")


async def test_the_holders_death_ends_every_process_of_the_session_and_pasta(host: _Host) -> None:
    async with _held(host) as held:
        with held.command("sleep", "300") as (command, descriptors):
            sleeping = subprocess.Popen(command, pass_fds=descriptors)
        with sleeping as running:
            pasta = [
                int(path.parent.name)
                for path in Path("/proc").glob("[0-9]*/cmdline")
                if path.read_bytes().split(b"\0")[-2:-1] == [str(held.pid).encode()]
                and b"--dns-forward" in path.read_bytes()
            ]
            assert len(pasta) == 1
            os.kill(held.pid, signal.SIGKILL)
            assert running.wait(15) != 0
            wait_for(lambda: process_has_ended(pasta[0]), deadline=15, message="pasta outlived the holder")
        with pytest.raises(SandboxError, match="is gone"):
            await held.confine("none")


async def test_a_holder_whose_creator_stops_before_keeping_it_ends(host: _Host) -> None:
    async with _started(host.plan(), host.tools) as (started, report):
        assert report == READY
        assert started.stdin is not None
        started.stdin.close()
        assert await asyncio.wait_for(started.wait(), 15) == 0


async def test_a_step_the_host_refuses_is_reported_in_one_line(host: _Host) -> None:
    (host.compute / "root").rmdir()
    async with _started(host.plan(), host.tools) as (started, report):
        assert report.startswith("build the session's root: ")
        assert "No such file or directory" in report
        assert await asyncio.wait_for(started.wait(), 15) == 1
