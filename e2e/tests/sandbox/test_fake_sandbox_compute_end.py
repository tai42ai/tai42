"""The end of a fake compute ends every process of it, the one that left its exec's process group included.

Driven through the provider's own primitives, which need no ledger.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SandboxError, SandboxSessionSpec
from tai42_kit.sandbox import LABEL_SESSION, ComputeHolder, permissive_policy, write_compute_record

from tai42_e2e.engine_code import codec, commands, protocol
from tai42_e2e.engine_home_files import engine_home_in, engine_lives
from tai42_e2e_fixtures import sandbox_compute_processes

from .conftest import fixture_module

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

# Prints the pid of a process it leaves running in a session, and so a process group, of its own.
_LEAVE_A_DAEMON = ["sh", "-c", "setsid sleep 600 </dev/null >/dev/null 2>&1 & echo $!"]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path.resolve()


@pytest.fixture
async def sandbox(root: Path) -> AsyncIterator[Any]:
    fake = fixture_module().FakeSandbox(root=str(root))
    fake.bind_policy(permissive_policy())
    yield fake
    for runtime in list(fake._runtimes.values()):
        await fake._destroy_session_resources(runtime, remove_workspace=True)


@pytest.fixture
def watched() -> Iterator[list[ComputeHolder]]:
    """The processes a test leaves in its computes, each by its pid and its start; ended with the test."""
    processes: list[ComputeHolder] = []
    yield processes
    for process in processes:
        if process.stands():
            os.kill(process.pid, signal.SIGKILL)


async def _compute(sandbox: Any, key: str) -> Any:
    return await sandbox._create_session_resources(
        SandboxSessionSpec(
            image="host",
            workspace_key=key,
            durability="persistent",
            ttl_seconds=60,
            home_path="/home/agent",
            labels={LABEL_SESSION: f"session-{key}"},
        )
    )


async def _daemon(runtime: Any, watched: list[ComputeHolder]) -> ComputeHolder:
    """Leave a daemon in the compute, through an exec that has ended."""
    result = await runtime.exec(_LEAVE_A_DAEMON, cwd=runtime.workspace_path, timeout_seconds=30, output_max_bytes=65536)
    watched.append(ComputeHolder.of_process(int(result.stdout)))
    assert watched[-1].stands()
    return watched[-1]


async def test_a_destroy_ends_the_daemon_an_exec_left(sandbox: Any, watched: list[ComputeHolder]) -> None:
    ended, standing = await _compute(sandbox, "ended"), await _compute(sandbox, "standing")
    daemon, other = await _daemon(ended, watched), await _daemon(standing, watched)
    await sandbox._destroy_session_resources(ended, remove_workspace=False)
    assert not daemon.stands()
    # Another compute's processes are its own.
    assert other.stands()


async def test_a_listed_computes_destroy_by_another_worker_ends_its_daemon(
    sandbox: Any, watched: list[ComputeHolder]
) -> None:
    daemon = await _daemon(await _compute(sandbox, "listed"), watched)
    peer = sandbox.peer()
    [listed] = await peer._list_labelled_objects()
    assert daemon.stands()
    assert await peer._destroy_labelled_object(listed) is True
    assert not daemon.stands()


async def test_the_fall_of_a_dead_workers_compute_ends_its_daemon(sandbox: Any, watched: list[ComputeHolder]) -> None:
    runtime = await _compute(sandbox, "fallen")
    daemon = await _daemon(runtime, watched)
    worker = subprocess.Popen(["sleep", "600"])
    holder = ComputeHolder.of_process(worker.pid)
    worker.kill()
    worker.wait(timeout=10)
    await write_compute_record(
        Path(runtime.id), workspace_key="fallen", session_id="session-fallen", durability="persistent", holder=holder
    )
    assert await sandbox._list_labelled_objects() == []
    assert not daemon.stands()


async def test_the_end_of_a_root_s_processes_ends_and_names_every_daemon_its_computes_left(
    sandbox: Any, root: Path, tmp_path: Path, watched: list[ComputeHolder]
) -> None:
    computes = [await _compute(sandbox, key) for key in ("one", "two")]
    daemons = [await _daemon(compute, watched) for compute in computes]
    compute_elsewhere = str(tmp_path.parent / "elsewhere" / "compute")
    with subprocess.Popen(
        ["sleep", "600"], env={**os.environ, sandbox_compute_processes.COMPUTE_VARIABLE: compute_elsewhere}
    ) as elsewhere:
        try:
            ended = await sandbox_compute_processes.end_processes_under(root)
            assert [daemon.stands() for daemon in daemons] == [False, False]
            # Each process it ended is named, with its compute.
            assert sorted((process.holder.pid, str(process.compute)) for process in ended) == sorted(
                (daemon.pid, compute.id) for daemon, compute in zip(daemons, computes, strict=True)
            )
            # A compute under another root keeps its processes.
            assert elsewhere.poll() is None
        finally:
            elsewhere.kill()


async def test_a_process_that_outlives_its_kill_fails_the_end(
    sandbox: Any, watched: list[ComputeHolder], monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = await _compute(sandbox, "stuck")
    daemon = await _daemon(runtime, watched)
    with monkeypatch.context() as patched:
        patched.setattr(sandbox_compute_processes, "_END_WAIT_SECONDS", 0.1)
        patched.setattr(sandbox_compute_processes.os, "kill", lambda pid, sent: None)
        with pytest.raises(SandboxError) as raised:
            await sandbox._destroy_session_resources(runtime, remove_workspace=False)
    assert str(raised.value) == f"the compute's processes {daemon.pid} still run 0.1 seconds after their kill"


async def test_the_engine_s_daemon_goes_with_its_compute(sandbox: Any) -> None:
    runtime = await _compute(sandbox, "engine")
    home = Path(sandbox.home_disk("engine"))
    engine_home = engine_home_in(home)
    shutil.copytree(
        Path(commands.__file__).parent, engine_home / "engine", ignore=shutil.ignore_patterns("__pycache__")
    )
    started = await runtime.exec(
        [*commands.ENGINE_COMMAND, commands.Command.START],
        cwd=str(engine_home),
        env={"HOME": SecretStr(str(home)), commands.WORKSPACE_VARIABLE: SecretStr(runtime.workspace_path)},
        stdin=_START_INPUT,
        timeout_seconds=30,
        output_max_bytes=65536,
    )
    assert (started.exit_code, started.stderr) == (0, "")
    assert engine_lives(engine_home)
    await sandbox._destroy_session_resources(runtime, remove_workspace=False)
    assert not engine_lives(engine_home)
