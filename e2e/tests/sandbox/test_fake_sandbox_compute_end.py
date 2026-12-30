"""A fake compute's life: held by its holder through the death of the worker that created it, and ended, by
its destroy or its holder's death, with every process of it, the one that left its exec's process group included.

Driven through the provider's own primitives, which need no ledger; a creating worker is a process of its own
(``compute_creator.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SandboxError
from tai42_kit.sandbox import (
    ComputeHolder,
    ListedCompute,
    ProviderRef,
    StartedHolder,
    host_compute_record,
    permissive_policy,
)
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.exec_channels import base_env_file, base_env_path, wrap_exec
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.open_reach_testing import open_reach_in_force
from tai42_kit.sandbox.reach_in_force import reach_in_force

from tai42_e2e import wait_for_async
from tai42_e2e.engine_code import codec, commands, protocol
from tai42_e2e.engine_home_files import engine_home_in, engine_lives
from tai42_e2e_fixtures import sandbox_compute_processes
from tai42_e2e_fixtures.sandbox_computes import compute_records

from .compute_creator import BEFORE_KEEP, CREATED, KEEPING, LEAVE_A_DAEMON
from .conftest import FAKE_HOME, FAKE_IMAGE, compute_holder, fake_spec, fixture_module

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

#: What the engine's start reads on its stdin.
_START_INPUT = codec.write_down_frame(
    protocol.StartFrame(
        options={"model": "acme"},
        frame_max_bytes=4096,
        scrub_transcript=False,
        log_tail_lines=20,
        lock_wait_interval_seconds=0.02,
        event_result_max_bytes=1024,
        turn_timeout_seconds=60,
        exec_timeout_seconds=60,
        remote_control=None,
    )
)

#: The program of a creating worker.
_CREATOR: Final = Path(__file__).with_name("compute_creator.py")

#: How long a creating worker, a process's end or a line it writes is waited for.
_WAIT_SECONDS: Final = 30.0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path.resolve()


@dataclass(frozen=True)
class _Compute:
    """A compute the provider made, by its reference, and its runtime session."""

    ref: ProviderRef
    runtime: Any


@pytest.fixture
async def sandbox(root: Path) -> AsyncIterator[Any]:
    fake = fixture_module().FakeSandbox(root=str(root))
    fake.bind_policy(permissive_policy())
    with open_reach_in_force():
        yield fake
        for listed in await _listed(fake):
            await fake._destroy_compute(listed.provider_ref)


@pytest.fixture
def watched() -> Iterator[list[ComputeHolder]]:
    """The processes a test leaves in its computes, each by its pid and its start; ended with the test."""
    processes: list[ComputeHolder] = []
    yield processes
    for process in processes:
        if process.stands():
            os.kill(process.pid, signal.SIGKILL)


def _row(key: str) -> SessionRow:
    spec = fake_spec(key, "persistent", ttl_seconds=60)
    return SessionRow(
        id=f"session-{key}",
        workspace_key=key,
        state="creating",
        durability=spec.durability,
        state_cause=None,
        state_detail=None,
        image=FAKE_IMAGE,
        cache_key=None,
        spec_digest="sha256:0",
        network=spec.network,
        isolation=None,
        cpu=None,
        memory_mb=None,
        home_path=FAKE_HOME,
        ttl_seconds=spec.ttl_seconds,
        expires_at=None,
        created_at="2020-01-01T00:00:00+00:00",
        workspace_path=None,
        provider_ref=None,
    )


async def _compute(sandbox: Any, key: str) -> _Compute:
    row = _row(key)
    spec = fake_spec(key, "persistent", ttl_seconds=60)
    await sandbox._ensure_disks(key, spec)
    ref = await sandbox._create_compute(row, spec, (), None, no_claim_to_lose)
    return _Compute(ref=ref, runtime=await sandbox._session(ref, row))


async def _listed(sandbox: Any) -> list[ListedCompute]:
    return [listed for listed in await sandbox._list_objects() if isinstance(listed, ListedCompute)]


async def _exec(runtime: Any, argv: list[str], *, cwd: str, stdin: bytes | None = None) -> ExecResult:
    return await runtime._exec(argv, cwd=cwd, stdin=stdin, timeout_seconds=30, max_output_bytes=65536)


async def _daemon(compute: _Compute, watched: list[ComputeHolder]) -> ComputeHolder:
    """Leave a daemon in the compute, through an exec that has ended."""
    result = await _exec(compute.runtime, LEAVE_A_DAEMON, cwd=compute.runtime.workspace_path)
    watched.append(ComputeHolder.of_process(int(result.stdout)))
    assert watched[-1].stands()
    return watched[-1]


async def test_a_destroy_ends_the_daemon_an_exec_left(sandbox: Any, watched: list[ComputeHolder]) -> None:
    ended, standing = await _compute(sandbox, "ended"), await _compute(sandbox, "standing")
    daemon, other = await _daemon(ended, watched), await _daemon(standing, watched)
    await sandbox._destroy_compute(ended.ref)
    assert not daemon.stands()
    # Another compute's processes are its own.
    assert other.stands()


async def test_a_listed_computes_destroy_by_another_worker_ends_its_daemon(
    sandbox: Any, watched: list[ComputeHolder]
) -> None:
    daemon = await _daemon(await _compute(sandbox, "listed"), watched)
    peer = sandbox.peer()
    [listed] = await _listed(peer)
    assert daemon.stands()
    assert await peer._destroy_compute(listed.provider_ref) is True
    assert not daemon.stands()


async def test_a_destroy_ends_the_holder_and_every_process_of_the_compute(
    sandbox: Any, watched: list[ComputeHolder]
) -> None:
    compute = await _compute(sandbox, "held")
    holder = compute_holder(compute.ref)
    daemon = await _daemon(compute, watched)
    assert f"{sandbox_compute_processes.COMPUTE_VARIABLE}={compute.runtime.id}" in _environment_of(holder.pid)
    assert await sandbox._destroy_compute(compute.ref) is True
    assert (holder.stands(), daemon.stands()) == (False, False)
    assert not Path(compute.runtime.id).exists()


@pytest.mark.parametrize("step", ["record", "keep"])
async def test_a_create_that_fails_at_its_holder_s_record_or_keep_ends_the_holder_and_removes_its_compute(
    sandbox: Any, root: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    failed = SandboxError(f"the {step} failed")
    kept = StartedHolder.keep

    async def _unwritten(*_args: object, **_kwargs: object) -> None:
        raise failed

    def _kept_then_failed(started: StartedHolder) -> None:
        kept(started)
        raise failed

    if step == "record":
        monkeypatch.setattr(fixture_module(), "write_compute_record", _unwritten)
    else:
        monkeypatch.setattr(StartedHolder, "keep", _kept_then_failed)
    with pytest.raises(SandboxError) as raised:
        await _compute(sandbox, "unheld")
    assert raised.value is failed
    assert sandbox.compute_dirs("unheld") == []
    # No process of the compute was left to end: its holder ended with the create.
    assert await sandbox_compute_processes.end_processes_under(root) == []


async def test_the_fall_of_a_compute_whose_holder_died_ends_its_daemon(
    sandbox: Any, watched: list[ComputeHolder]
) -> None:
    compute = await _compute(sandbox, "fallen")
    daemon = await _daemon(compute, watched)
    await _fall(compute)
    assert await _listed(sandbox) == []
    assert not Path(compute.runtime.id).exists()
    assert not daemon.stands()


@pytest.mark.parametrize("removal", ["create on its key", "reach apply"])
async def test_a_create_or_reach_apply_that_removes_a_compute_whose_holder_died_ends_its_daemon(
    sandbox: Any, watched: list[ComputeHolder], removal: str
) -> None:
    compute = await _compute(sandbox, "fallen")
    daemon = await _daemon(compute, watched)
    await _fall(compute)
    if removal == "create on its key":
        await _compute(sandbox, "fallen")
    else:
        await sandbox._apply_reach_policy(reach_in_force())
    assert not Path(compute.runtime.id).exists()
    assert not daemon.stands()


async def test_a_fallen_compute_that_cannot_be_removed_is_listed_with_the_failure_and_its_daemon_ended(
    sandbox: Any, watched: list[ComputeHolder], monkeypatch: pytest.MonkeyPatch
) -> None:
    fallen, standing = await _compute(sandbox, "fallen"), await _compute(sandbox, "standing")
    daemon, other = await _daemon(fallen, watched), await _daemon(standing, watched)
    await _fall(fallen)
    with monkeypatch.context() as patched:
        patched.setattr(host_compute_record, "remove_host_tree", _busy)
        failures = {listed.workspace_key: listed.removal_failure for listed in await _listed(sandbox)}
    assert failures["standing"] is None
    assert str(failures["fallen"]) == f"the compute directory {fallen.runtime.id} cannot be removed: busy"
    assert (daemon.stands(), other.stands()) == (False, True)


async def test_a_reach_apply_writes_no_record_of_a_fallen_compute_it_cannot_remove(
    sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fallen, standing = await _compute(sandbox, "fallen"), await _compute(sandbox, "standing")
    await _fall(fallen)
    written: list[str] = []

    async def _written(directory: Path, **_: object) -> None:
        written.append(str(directory))

    with monkeypatch.context() as patched:
        patched.setattr(host_compute_record, "remove_host_tree", _busy)
        patched.setattr(fixture_module(), "write_compute_record", _written)
        await sandbox._apply_reach_policy(reach_in_force())
    assert written == [standing.runtime.id]


async def test_a_compute_stands_after_its_creating_worker_is_killed_and_another_worker_reaches_it(
    sandbox: Any, root: Path, watched: list[ComputeHolder]
) -> None:
    row = _row("outlived")
    await sandbox._ensure_disks(row.workspace_key, fake_spec("outlived", "persistent"))
    with _creator(root, row, CREATED) as creator:
        made = json.loads(await _line_of(creator))
        ref, daemon = made["ref"], ComputeHolder.of_process(made["daemon"])
        watched.append(daemon)
        creator.kill()
        creator.wait(timeout=_WAIT_SECONDS)
    holder = compute_holder(ref)
    peer = sandbox.peer()
    assert [listed.provider_ref for listed in await _listed(peer)] == [ref]
    assert (holder.stands(), daemon.stands()) == (True, True)
    runtime = await peer._session(ref, row)
    reached = await _exec(runtime, ["sh", "-c", "pwd; echo reached"], cwd=runtime.workspace_path)
    assert (reached.exit_code, reached.stdout) == (0, f"{runtime.workspace_path}\nreached\n"), reached
    assert await peer._destroy_compute(ref) is True
    assert (holder.stands(), daemon.stands()) == (False, False)


async def test_a_creator_stopped_before_it_kept_the_holder_leaves_no_holder_and_no_compute(
    sandbox: Any, root: Path
) -> None:
    row = _row("unkept")
    await sandbox._ensure_disks(row.workspace_key, fake_spec("unkept", "persistent"))
    with _creator(root, row, BEFORE_KEEP) as creator:
        assert await _line_of(creator) == KEEPING
        (record,) = compute_records(str(root), "unkept")
        assert record.holder is not None
        assert record.holder.stands()
        creator.kill()
        creator.wait(timeout=_WAIT_SECONDS)
    await _ended(record.holder)
    assert await _listed(sandbox) == []
    assert sandbox.compute_dirs("unkept") == []


async def test_the_end_of_a_root_s_processes_ends_them_all_and_names_those_whose_compute_was_gone(
    sandbox: Any, root: Path, tmp_path: Path, watched: list[ComputeHolder]
) -> None:
    standing, gone = await _compute(sandbox, "standing"), await _compute(sandbox, "gone")
    processes = [
        process
        for compute in (standing, gone)
        for process in (compute_holder(compute.ref), await _daemon(compute, watched))
    ]
    # The directory of a compute gone without its processes' end.
    shutil.rmtree(gone.runtime.id)
    compute_elsewhere = str(tmp_path.parent / "elsewhere" / "compute")
    with subprocess.Popen(
        ["sleep", "600"], env={**os.environ, sandbox_compute_processes.COMPUTE_VARIABLE: compute_elsewhere}
    ) as elsewhere:
        try:
            named = await sandbox_compute_processes.end_processes_under(root)
            assert [process.stands() for process in processes] == [False] * 4
            # Each process of the gone compute is named, with its compute.
            assert sorted((process.holder.pid, str(process.compute)) for process in named) == sorted(
                (process.pid, gone.runtime.id) for process in processes[2:]
            )
            # A compute under another root keeps its processes.
            assert elsewhere.poll() is None
        finally:
            elsewhere.kill()


async def test_a_process_that_outlives_its_kill_fails_the_end(
    sandbox: Any, watched: list[ComputeHolder], monkeypatch: pytest.MonkeyPatch
) -> None:
    compute = await _compute(sandbox, "stuck")
    daemon = await _daemon(compute, watched)
    with monkeypatch.context() as patched:
        patched.setattr(sandbox_compute_processes, "_END_WAIT_SECONDS", 0.1)
        patched.setattr(sandbox_compute_processes.os, "kill", lambda pid, sent: None)
        with pytest.raises(SandboxError) as raised:
            await sandbox._destroy_compute(compute.ref)
    named = re.fullmatch(
        r"the compute's processes ([\d, ]+) still run 0\.1 seconds after their kill", str(raised.value)
    )
    assert named is not None, raised.value
    assert sorted(int(pid) for pid in named[1].split(", ")) == sorted([compute_holder(compute.ref).pid, daemon.pid])


async def test_the_engine_s_daemon_goes_with_its_compute(sandbox: Any) -> None:
    compute = await _compute(sandbox, "engine")
    runtime = compute.runtime
    home = Path(sandbox.home_disk("engine"))
    engine_home = engine_home_in(home)
    shutil.copytree(
        Path(commands.__file__).parent, engine_home / "engine", ignore=shutil.ignore_patterns("__pycache__")
    )
    env_file = base_env_path(runtime.private_dir_path)
    Path(env_file).write_bytes(
        base_env_file({commands.WORKSPACE_VARIABLE: SecretStr(runtime.workspace_path)}, home_path=str(home))
    )
    start = wrap_exec([*commands.ENGINE_COMMAND, commands.Command.START], env_file=env_file, block_length=0)
    started = await _exec(runtime, start, cwd=str(engine_home), stdin=_START_INPUT)
    assert (started.exit_code, started.stderr) == (0, "")
    assert engine_lives(engine_home)
    await sandbox._destroy_compute(compute.ref)
    assert not engine_lives(engine_home)


@contextlib.contextmanager
def _creator(root: Path, row: SessionRow, stop: str) -> Iterator[subprocess.Popen[str]]:
    """A creating worker of ``row``'s compute under ``root``, stopping at ``stop``; killed with the block."""
    with subprocess.Popen(
        [sys.executable, str(_CREATOR), str(root), stop],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as creator:
        try:
            assert creator.stdin is not None
            creator.stdin.write(json.dumps(dataclasses.asdict(row)) + "\n")
            creator.stdin.write(fake_spec(row.workspace_key, "persistent", ttl_seconds=60).model_dump_json() + "\n")
            creator.stdin.flush()
            yield creator
        finally:
            creator.kill()


async def _line_of(creator: subprocess.Popen[str]) -> str:
    """The next line the creating worker writes."""
    assert creator.stdout is not None
    line = await asyncio.wait_for(asyncio.to_thread(creator.stdout.readline), _WAIT_SECONDS)
    assert line, f"the creating worker ended with {creator.wait(timeout=_WAIT_SECONDS)} before it wrote its line"
    return line.rstrip("\n")


def _busy(*_: object, **__: object) -> None:
    raise OSError("busy")


async def _fall(compute: _Compute) -> None:
    """Kill the compute's holder and wait for its end."""
    holder = compute_holder(compute.ref)
    os.kill(holder.pid, signal.SIGKILL)
    await _ended(holder)


async def _ended(process: ComputeHolder) -> None:
    async def ended() -> bool:
        return not process.stands()

    await wait_for_async(ended, deadline=_WAIT_SECONDS, message=f"process {process.pid} never ended")


def _environment_of(pid: int) -> list[str]:
    return Path(f"/proc/{pid}/environ").read_bytes().decode().split("\0")
