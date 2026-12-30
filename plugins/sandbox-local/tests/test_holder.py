"""The holder process: its command and report, its set-up's order, its rule door and its reaping."""

from __future__ import annotations

import asyncio
import io
import os
import signal
import subprocess
import sys
import threading
import venv
from collections.abc import Iterator
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError
from tai42_kit.time_testing import poll_until_blocking

from tai42_sandbox_local import holder
from tai42_sandbox_local.holder import HolderPlan, RuleAnswer, RuleLists, holder_argv, holder_pid
from tai42_sandbox_local.network import make_rule_door, write_rule_lists
from tai42_sandbox_local.provider import LocalSandbox
from tai42_sandbox_local.session_root import DiskMount, RootPlan

from .conftest import create_compute
from .fake_host import FakeHost


def _tool(directory: Path, name: str, body: str) -> str:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def compute(tmp_path: Path) -> Path:
    directory = tmp_path / "compute"
    (directory / "root").mkdir(parents=True)
    return directory


@pytest.fixture
def plan(compute: Path) -> HolderPlan:
    """A plan whose tools are scripts: each restore keeps its input, and refuses one that holds ``BAD``."""
    restore = "/bin/cat > {kept}; if /bin/grep -q BAD {kept}; then echo 'line 2 failed' >&2; exit 2; fi"
    return HolderPlan(
        compute_directory=str(compute),
        root=RootPlan(
            mount_point=str(compute / "root"),
            hidden=str(compute.parent),
            disks=(DiskMount("/a", "/workspace"), DiskMount("/b", "/b", read_only=True)),
            resolver="192.0.2.53",
        ),
        ip=_tool(compute, "ip", "true"),
        pivot_root=_tool(compute, "pivot_root", "true"),
        iptables_restore=_tool(compute, "iptables-restore", restore.format(kept=compute / "v4")),
        ip6tables_restore=_tool(compute, "ip6tables-restore", restore.format(kept=compute / "v6")),
    )


@pytest.fixture
def own_signals() -> Iterator[None]:
    """The process's signal handling as it was, whatever the holder's code set."""
    handlers = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGCHLD)}
    wake = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(wake)
    yield
    signal.set_wakeup_fd(wake)
    for number, handler in handlers.items():
        signal.signal(number, handler)


def test_the_command_makes_every_namespace_and_hands_the_plan_over_whole(plan: HolderPlan) -> None:
    argv = holder_argv("/usr/bin/unshare", plan)
    assert argv[: argv.index("--")] == [
        *("/usr/bin/unshare", "--user", "--map-current-user", "--keep-caps", "--net", "--mount", "--pid"),
        *("--fork", "--kill-child", "--mount-proc"),
    ]
    assert HolderPlan.from_argument(argv[-1]) == plan


def test_the_holders_pid_is_the_one_childs_of_the_started_process() -> None:
    with subprocess.Popen(["/bin/sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE) as started:
        assert started.stdout is not None
        child = int(started.stdout.readline())
        assert holder_pid(started.pid) == child
        with pytest.raises(ProcessLookupError, match="has 0 children"):
            holder_pid(child)
        os.kill(child, signal.SIGKILL)


def test_the_holder_runs_with_no_app_and_reports_a_failed_step_in_one_line(plan: HolderPlan) -> None:
    command = holder_argv("unshare", plan)
    ended = subprocess.run(command[command.index("--") + 1 :], capture_output=True, text=True, env={}, check=False)
    assert ended.returncode == 1, ended.stderr
    assert ended.stdout.startswith("open the holder's rule door: [Errno 2] No such file or directory")
    assert ended.stdout.count("\n") == 1
    assert ended.stderr == ""


async def test_a_session_s_holder_starts_where_only_the_running_process_finds_the_package(
    sandbox: LocalSandbox, fake_host: FakeHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interpreter has no package installed; the holder's own report of a later step shows that it ran."""
    venv.create(tmp_path / "bare", symlinks=True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bare" / "bin" / "python"))
    _tool(fake_host.bin, "unshare", 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"')
    _tool(fake_host.bin, "ip", "echo refused >&2; exit 3")
    with pytest.raises(SandboxError, match="bring the namespace's loopback up: ip ended with 3: refused"):
        await create_compute(sandbox)


def test_the_holder_imports_the_standard_library_alone() -> None:
    code = (
        "import sys; from tai42_sandbox_local import holder;"
        "print(sorted({name.partition('.')[0] for name in sys.modules} - sys.stdlib_module_names))"
    )
    ended = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, env=_source_path())
    assert ended.stdout == "['__main__', 'tai42_sandbox_local']\n", ended.stderr


def _source_path() -> dict[str, str]:
    return {"PYTHONPATH": str(Path(holder.__file__).parents[1])}


@pytest.mark.usefixtures("own_signals")
def test_a_tool_that_fails_is_the_steps_error_with_what_it_wrote(
    plan: HolderPlan, compute: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_rule_door(compute)
    _tool(compute, "ip", "echo 'not\npermitted' >&2; exit 3")
    assert holder.main(holder_argv("unshare", plan)[-1]) == 1
    assert capsys.readouterr().out == "bring the namespace's loopback up: ip ended with 3: not permitted\n"


class _RecordedSetUp:
    """The set-up's acts on the host, recorded instead of made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.acts: list[object] = []
        monkeypatch.setattr(holder, "SystemMounts", lambda: self)
        monkeypatch.setattr(holder, "build_session_root", lambda plan, mounts: self.acts.append(("root", plan)))
        monkeypatch.setattr(holder, "_run_tool", lambda argv: self.acts.append(argv))
        monkeypatch.setattr(os, "chdir", lambda path: self.acts.append(("chdir", path)))

    def detach(self, target: str) -> None:
        self.acts.append(("detach", target))


@pytest.mark.usefixtures("own_signals")
@pytest.mark.parametrize("said", ["", "no\n"])
def test_a_holder_not_kept_exits_once_its_namespaces_are_set_up(
    plan: HolderPlan, compute: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], said: str
) -> None:
    make_rule_door(compute)
    recorded = _RecordedSetUp(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(said))
    assert holder.main(holder_argv("unshare", plan)[-1]) == 0
    assert capsys.readouterr().out == "ready\n"
    assert recorded.acts == [
        [plan.ip, "link", "set", "lo", "up"],
        ("root", plan.root),
        ("chdir", plan.root.mount_point),
        [plan.pivot_root, ".", "."],
        ("detach", "."),
        ("chdir", "/"),
    ]


class _Stopped(BaseException):
    pass


@pytest.mark.usefixtures("own_signals")
def test_a_kept_holder_serves_its_door(plan: HolderPlan, compute: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_rule_door(compute)
    _RecordedSetUp(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("keep\n"))
    monkeypatch.setattr(holder, "_reap", lambda: None)

    def serve(rules: int, result: int, woken: int, served: HolderPlan) -> None:
        assert [os.readlink(f"/proc/self/fd/{fd}") for fd in (rules, result)] == [
            str(compute / "rules"),
            str(compute / "result"),
        ]
        assert served == plan
        raise _Stopped

    monkeypatch.setattr(holder, "serve", serve)
    with pytest.raises(_Stopped):
        holder.main(holder_argv("unshare", plan)[-1])


@pytest.fixture
def served(plan: HolderPlan, compute: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The compute directory of a door being served."""
    make_rule_door(compute)
    rules, result = (os.open(compute / name, os.O_RDWR) for name in ("rules", "result"))
    woken, wake = os.pipe()

    def stop() -> None:
        raise _Stopped

    monkeypatch.setattr(holder, "_reap", stop)

    def serve() -> None:
        with pytest.raises(_Stopped):
            holder.serve(rules, result, woken, plan)

    thread = threading.Thread(target=serve)
    thread.start()
    yield compute
    os.write(wake, b"\0")
    poll_until_blocking(lambda: not thread.is_alive())
    for descriptor in (rules, result, woken, wake):
        os.close(descriptor)


async def test_both_lists_are_restored_whole_and_answered(served: Path) -> None:
    lists = RuleLists("*filter\nCOMMIT\n", "*filter\n:OUTPUT ACCEPT [0:0]\nCOMMIT\n")
    await write_rule_lists(served, lists, owner="session sbx-ws")
    assert ((served / "v4").read_text(), (served / "v6").read_text()) == (lists.v4, lists.v6)


async def test_lists_larger_than_the_fifo_holds_go_through(served: Path) -> None:
    lists = RuleLists("# a line of a long list\n" * 20_000, "")
    await write_rule_lists(served, lists, owner="session sbx-ws")
    assert (served / "v4").read_text() == lists.v4


@pytest.mark.parametrize(
    ("lists", "tool"), [(RuleLists("BAD", ""), "iptables-restore"), (RuleLists("", "BAD"), "ip6tables-restore")]
)
async def test_a_refused_list_answers_the_restores_error_and_the_door_goes_on(
    served: Path, lists: RuleLists, tool: str
) -> None:
    with pytest.raises(SandboxError, match=f"could not apply the rules: {tool} ended with 2: line 2 failed"):
        await write_rule_lists(served, lists, owner="session sbx-ws")
    await write_rule_lists(served, RuleLists("good", "good"), owner="session sbx-ws")


async def test_a_writer_that_stopped_spoils_nothing_for_the_next(served: Path) -> None:
    whole = RuleLists("stopped before its answer", "").request("1")
    with open(served / "rules", "wb", buffering=0) as rules:
        rules.write(whole)
        rules.write(RuleLists("stopped in its request", "").request("2")[:20])
        rules.write(b"\n[1]\n")
    await write_rule_lists(served, RuleLists("next", "next"), owner="session sbx-ws")
    assert (served / "v4").read_text() == "next"


def test_an_answer_reads_back_as_it_was_written() -> None:
    for answer in (RuleAnswer("1", None), RuleAnswer("2", "two\nlines")):
        line = answer.line()
        assert line.count(b"\n") == 1
        assert RuleAnswer.of_line(line) == answer


def test_what_a_command_leaves_behind_is_reaped(plan: HolderPlan, compute: Path) -> None:
    """The process adopts its orphans here, as the first process of a pid namespace does."""
    make_rule_door(compute)
    code = (
        "import ctypes, os, subprocess, sys; from tai42_sandbox_local import holder;"
        "ctypes.CDLL(None).prctl(36, 1, 0, 0, 0);"
        "rules, result = (os.open(os.path.join(sys.argv[1], n), os.O_RDWR) for n in ('rules', 'result'));"
        "woken = holder._watch_children();"
        "subprocess.run(['/bin/sh', '-c', 'sleep 0.5 & sleep 0.5 & sleep 60 &'], stdout=subprocess.DEVNULL);"
        "print('serving', flush=True);"
        "holder.serve(rules, result, woken, holder.HolderPlan.from_argument(sys.argv[2]))"
    )
    command = [sys.executable, "-c", code, str(compute), holder_argv("unshare", plan)[-1]]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as serving:
        assert serving.stdout is not None
        assert serving.stdout.readline() == b"serving\n"
        children = Path(f"/proc/{serving.pid}/task/{serving.pid}/children")
        assert len(children.read_text().split()) == 3
        poll_until_blocking(lambda: len(children.read_text().split()) == 1)
        asyncio.run(write_rule_lists(compute, RuleLists("still", "served"), owner="session sbx-ws"))
        os.kill(int(children.read_text()), signal.SIGKILL)
        poll_until_blocking(lambda: children.read_text() == "")
        serving.kill()


def test_every_child_that_ended_is_reaped(monkeypatch: pytest.MonkeyPatch) -> None:
    ended = [(5, 0), (6, 0), (0, 0)]
    monkeypatch.setattr(os, "waitpid", lambda pid, options: ended.pop(0))
    holder._reap()
    assert ended == []

    def none_left(pid: int, options: int) -> tuple[int, int]:
        raise ChildProcessError

    monkeypatch.setattr(os, "waitpid", none_left)
    holder._reap()


@pytest.mark.usefixtures("own_signals")
def test_a_childs_end_wakes_the_holder() -> None:
    woken = holder._watch_children()
    with pytest.raises(BlockingIOError):
        os.read(woken, 1)
    signal.raise_signal(signal.SIGCHLD)
    assert os.read(woken, 1) == bytes([signal.SIGCHLD])
