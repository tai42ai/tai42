"""The holder of a session's namespaces: the process that sets them up, keeps them open and writes their rules.

It is :func:`main`, run by the command of :func:`holder_argv` as the first process of the session's
pid namespace: every process of the session ends with it, and it reaps what they leave behind. Before
it keeps the namespaces open it

- opens its rule door, two fifos of the compute directory its root hides,
- brings the loopback up and builds the session's root,
- writes one line to its stdout: :data:`READY`, or ``<step>: <error>`` for the step it could not do,
- reads one line from its stdin: :data:`KEEP`, or the end of it, at which it exits.

It then serves its rule door: a :class:`RuleLists` request is one line of the ``rules`` fifo and its
answer one line of the ``result`` fifo, both made and read here for either side. A request names an id
that its answer carries back, since a writer that stopped leaves its answer unread in the fifo.

Only the standard library is imported, and all of it at the start: the session's root may hide where
it is installed.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NoReturn

from tai42_sandbox_local.session_root import DiskMount, RootPlan, SystemMounts, build_session_root

READY = "ready"
KEEP = "keep"

# The fifos of a compute directory: the holder reads the first and writes the second.
RULES_FIFO = "rules"
RESULT_FIFO = "result"

_READ_BYTES = 64 * 1024

# Run with the directory this package stands in and the plan: the running process may find the package on
# a search path the interpreter does not start with. Put last, the directory covers no standard module.
_START = (
    "import sys; sys.path.append(sys.argv[1]); from tai42_sandbox_local.holder import main; sys.exit(main(sys.argv[2]))"
)


@dataclass(frozen=True)
class HolderPlan:
    """What a holder sets up: its compute directory, its root, and the host's tools it runs, by path."""

    compute_directory: str
    root: RootPlan
    ip: str
    pivot_root: str
    iptables_restore: str
    ip6tables_restore: str

    @classmethod
    def from_argument(cls, argument: str) -> HolderPlan:
        """The plan :func:`holder_argv` handed over as ``argument``."""
        fields = json.loads(argument)
        root = fields.pop("root")
        disks = tuple(DiskMount(**disk) for disk in root.pop("disks"))
        return cls(root=RootPlan(disks=disks, **root), **fields)


def holder_argv(unshare: str, plan: HolderPlan) -> list[str]:
    """The command that starts a holder of ``plan`` in namespaces of its own, ``unshare`` the tool's path."""
    return [
        unshare,
        "--user",
        "--map-current-user",
        "--keep-caps",
        "--net",
        "--mount",
        "--pid",
        "--fork",
        "--kill-child",
        "--mount-proc",
        "--",
        sys.executable,
        "-c",
        _START,
        str(Path(__file__).parents[1]),
        json.dumps(asdict(plan)),
    ]


def holder_pid(started_pid: int) -> int:
    """The host's pid of the holder, ``started_pid`` being the process :func:`holder_argv` was started as.

    That process stays in the host's pid namespace and the holder is its one child, so this is read
    once the holder reported :data:`READY`.
    """
    with open(f"/proc/{started_pid}/task/{started_pid}/children", encoding="ascii") as file:
        children = file.read().split()
    if len(children) != 1:
        raise ProcessLookupError(f"process {started_pid} has {len(children)} children, not the one holder")
    return int(children[0])


@dataclass(frozen=True)
class RuleLists:
    """A namespace's whole rule list: the ``iptables-restore`` input and the ``ip6tables-restore`` one."""

    v4: str
    v6: str

    def request(self, request_id: str) -> bytes:
        """The request that asks for these lists.

        The line feed before it ends whatever a writer that stopped left unfinished.
        """
        return b"\n" + json.dumps({"id": request_id, **asdict(self)}).encode() + b"\n"


@dataclass(frozen=True)
class RuleAnswer:
    """The holder's answer to the request ``request_id``: the ``error`` its lists were refused with, or none."""

    request_id: str
    error: str | None

    def line(self) -> bytes:
        """The answer as the holder writes it."""
        return json.dumps(asdict(self)).encode() + b"\n"

    @classmethod
    def of_line(cls, line: bytes) -> RuleAnswer:
        """The answer a line of the ``result`` fifo holds."""
        return cls(**json.loads(line))


class _SetUpError(Exception):
    """A step of the set-up failed; its text is the holder's one line about it."""


@contextmanager
def _step(what: str) -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise _SetUpError(f"{what}: {error}") from error


# The lock guards a host's table from its other writers. A namespace's has this holder alone, which
# may not open the host's lock file, so each run locks a file of its own process.
_TOOL_ENVIRONMENT = {"XTABLES_LOCKFILE": "/proc/self/comm"}


def _run_tool(argv: Sequence[str], text: str = "") -> None:
    """Run one of the host's tools on ``text``; one that fails raises :class:`OSError` with what it wrote."""
    ended = subprocess.run(  # noqa: S603 - the provider's own command, no shell
        argv,
        input=text.encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=_TOOL_ENVIRONMENT,
        check=False,
    )
    if ended.returncode != 0:
        said = ended.stderr.decode(errors="replace").strip()
        raise OSError(f"{os.path.basename(argv[0])} ended with {ended.returncode}: {said}")


def _set_up(plan: HolderPlan) -> tuple[int, int]:
    """Set the namespaces up; return the rule door's two descriptors."""
    with _step("open the holder's rule door"):
        # Open for both ways, a fifo never reads as ended between two writers, and never waits for one here.
        rules, result = (
            os.open(os.path.join(plan.compute_directory, name), os.O_RDWR | os.O_CLOEXEC)
            for name in (RULES_FIFO, RESULT_FIFO)
        )
    with _step("bring the namespace's loopback up"):
        _run_tool([plan.ip, "link", "set", "lo", "up"])
    with _step("build the session's root"):
        mounts = SystemMounts()
        build_session_root(plan.root, mounts)
        os.chdir(plan.root.mount_point)
        # The old root lands on top of the new one, where the detach finds it.
        _run_tool([plan.pivot_root, ".", "."])
        mounts.detach(".")
        os.chdir("/")
    return rules, result


def _watch_children() -> int:
    """Have the end of a child wake a read; return the descriptor to read."""
    woken, wake = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    signal.set_wakeup_fd(wake, warn_on_full_buffer=False)
    signal.signal(signal.SIGCHLD, lambda _signal, _frame: None)
    return woken


def _reap() -> None:
    """Reap every child that has ended."""
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def _answer(line: bytes, plan: HolderPlan) -> RuleAnswer | None:
    """Apply the request ``line`` holds; ``None`` for a line that is no whole request, whose writer stopped."""
    try:
        request = json.loads(line)
        request_id, lists = request.pop("id"), RuleLists(**request)
    except (ValueError, AttributeError, KeyError, TypeError):
        return None
    try:
        _run_tool([plan.iptables_restore], lists.v4)
        _run_tool([plan.ip6tables_restore], lists.v6)
    except OSError as error:
        return RuleAnswer(request_id, str(error))
    return RuleAnswer(request_id, None)


def serve(rules: int, result: int, woken: int, plan: HolderPlan) -> NoReturn:
    """Answer every request of the ``rules`` descriptor on ``result``, and reap whenever ``woken`` reads."""
    poller = select.poll()
    poller.register(rules, select.POLLIN)
    poller.register(woken, select.POLLIN)
    unfinished = b""
    while True:
        for descriptor, _events in poller.poll():
            read = os.read(descriptor, _READ_BYTES)
            if descriptor == woken:
                _reap()
                continue
            *lines, unfinished = (unfinished + read).split(b"\n")
            for line in lines:
                answer = _answer(line, plan)
                if answer is not None:
                    _write_whole(result, answer.line())


def _write_whole(descriptor: int, data: bytes) -> None:
    while data:
        data = data[os.write(descriptor, data) :]


def _report(line: str) -> None:
    """Write ``line`` to the holder's stdout, which whoever started it reads."""
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def main(argument: str) -> int:
    """Set up, report, wait to be kept, and serve until killed; return the exit code of a holder not kept."""
    # The first process of a pid namespace takes no signal of the session's that it does not handle.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    plan = HolderPlan.from_argument(argument)
    try:
        rules, result = _set_up(plan)
    except _SetUpError as error:
        _report(" ".join(str(error).split()))
        return 1
    woken = _watch_children()
    _report(READY)
    if sys.stdin.readline() != f"{KEEP}\n":
        return 0
    _reap()
    serve(rules, result, woken, plan)
