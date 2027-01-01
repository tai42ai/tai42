"""Harness self-test: the session sets' worker helpers act on the worker that holds the session, whichever it is.

Each stack is rendered with no server started: a process that sleeps stands for each one that boots the app, so a kill
is a real one. On the take-over stack a case can have the session-holder route served on each replica's port, with the
token it gives.
The token the session's record names is the case's own.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from tai42_e2e import StackResources, holding_worker, port_ownership, ports, readiness, spawning
from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.holding_worker import (
    holding_process,
    kill_the_holder,
    lose_the_holder,
    port_beside,
    respawn_after_the_engine_ended_it,
    worker_log_since,
    worker_log_size,
)
from tai42_e2e.manifests import build_session_routes_stack, build_sessions_takeover_stack
from tai42_e2e.procs import ProcessHandle
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import Topology
from tai42_e2e.variants import resolve_variants
from tai42_e2e_fixtures.session_holder_names import SESSION_HOLDER_PATH
from tai42_e2e_waiting import WaitTimeoutError

from ._resources_support import UNSERVED_BROKER_URL, never_booted_resources

if TYPE_CHECKING:
    from tai42_e2e import Infra
    from tai42_e2e.topology import StackConfig, _ProcSpec
    from tai42_e2e.variants import Variants

pytestmark = pytest.mark.needs("no-stack")

#: The take-over stack's two replicas, as a boot names them; the sets' default client sends through the first.
REPLICAS = ("serve-a", "serve-b")

#: The session-routes stack's processes that boot the app and bind no port, on the backend with a beat.
BACKEND_PROCESSES = ("backend", "backend-beat")

SESSION = "a-session"


def _resources() -> StackResources:
    return never_booted_resources(connectors_kek="k", connectors_state_hmac_key="h", broker_url=UNSERVED_BROKER_URL)


def _spawned_unstarted(stack: TaiStack, spec: _ProcSpec) -> None:
    """Record the process a boot spawns, its handle never started and its command a sleep."""
    stack.specs[spec.name] = spec
    stack.procs[spec.name] = ProcessHandle(
        name=spec.name, argv=["sleep", "600"], cwd=spec.cwd, env=spec.env, log_path=spec.log_path
    )


@contextmanager
def _spawned(
    builder: Callable[[StackResources, Variants], StackConfig],
    settings: HarnessSettings,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TaiStack]:
    """The stack ``builder`` gives as its boot spawns it, a sleep running for each process that boots the app."""
    infra = cast("Infra", SimpleNamespace(settings=settings, variants=resolve_variants(settings)))
    stack = TaiStack(builder(_resources(), infra.variants), infra, _resources(), root)
    monkeypatch.setattr(spawning, "spawn", _spawned_unstarted)
    monkeypatch.setattr(port_ownership, "ensure_own_ports", lambda _stack: None)
    monkeypatch.setattr(readiness, "wait_ready", lambda _stack: None)
    monkeypatch.setattr(stack.supervisor, "start", lambda: None)
    stack.boot()
    started = [stack.procs[name] for name in stack.procs if name != "metrics"]
    for process in started:
        process.start()
    yield stack
    for process in started:
        process.terminate()
    for port in stack.allocated_ports:
        ports.release_port(port)


@pytest.fixture
def takeover_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TaiStack]:
    with _spawned(build_sessions_takeover_stack, HarnessSettings(), tmp_path, monkeypatch) as stack:
        yield stack


@pytest.fixture
def routes_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TaiStack]:
    """The session-routes stack on the backend that runs a beat beside its worker."""
    with _spawned(build_session_routes_stack, HarnessSettings(backend="celery"), tmp_path, monkeypatch) as stack:
        yield stack


@dataclass
class Holds:
    """What a session's record and each replica's worker say of its hold: the record's token, and each worker's."""

    recorded: str | None = None
    carried: dict[str, str | None] = field(default_factory=dict[str, str | None])


@pytest.fixture
def holds(takeover_stack: TaiStack, monkeypatch: pytest.MonkeyPatch) -> Iterator[Holds]:
    """The hold of ``SESSION`` as a case gives it, each replica's worker answering for its own."""
    said = Holds()
    monkeypatch.setattr(holding_worker, "stored_holder", lambda _stack, _session_id: said.recorded)

    def serving(replica: str) -> ThreadedServer:
        async def answer(request: Request) -> JSONResponse:
            assert request.path_params["session_id"] == SESSION
            return JSONResponse({"data": {"token": said.carried.get(replica)}})

        [port] = takeover_stack.ports_for(replica)
        return ThreadedServer(Starlette(routes=[Route(SESSION_HOLDER_PATH, answer)]), takeover_stack.host, port)

    with serving("serve-a"), serving("serve-b"):
        yield said


@pytest.fixture
def restarted(takeover_stack: TaiStack, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each process the case's helpers respawn, in order."""
    names: list[str] = []
    monkeypatch.setattr(takeover_stack, "restart", names.append)
    return names


def test_the_take_over_stack_runs_two_replicas(takeover_stack: TaiStack) -> None:
    assert takeover_stack.config.topology is Topology.REPLICAS
    assert len(takeover_stack.app_ports) == 2


@pytest.mark.parametrize("replica", REPLICAS)
async def test_the_holding_process_is_the_one_whose_worker_carries_the_recorded_hold(
    takeover_stack: TaiStack, holds: Holds, replica: str
) -> None:
    holds.recorded, holds.carried = "held", {replica: "held"}

    holder = await holding_process(takeover_stack, SESSION)

    assert holder == replica
    assert [port_beside(takeover_stack, holder)] == [
        port for port in takeover_stack.app_ports if [port] != takeover_stack.ports_for(replica)
    ]


async def test_a_stalled_worker_s_old_hold_is_not_taken_for_the_session_s(
    takeover_stack: TaiStack, holds: Holds
) -> None:
    holds.recorded, holds.carried = "taken over", {"serve-a": "lapsed", "serve-b": "taken over"}

    assert await holding_process(takeover_stack, SESSION) == "serve-b"


@pytest.mark.parametrize("recorded", [None, "of a worker that is gone"])
async def test_a_session_no_worker_holds_has_no_holding_process(
    takeover_stack: TaiStack, holds: Holds, monkeypatch: pytest.MonkeyPatch, recorded: str | None
) -> None:
    monkeypatch.setattr(holding_worker, "HOLD_DEADLINE", 0.3)
    holds.recorded = recorded

    with pytest.raises(WaitTimeoutError, match=f"no worker holds session {SESSION}"):
        await lose_the_holder(takeover_stack, SESSION)

    assert all(takeover_stack.process(replica).is_running() for replica in REPLICAS)


@pytest.mark.parametrize("replica", REPLICAS)
async def test_the_lost_holder_is_the_worker_that_held_the_session(
    takeover_stack: TaiStack, holds: Holds, restarted: list[str], replica: str
) -> None:
    holds.recorded, holds.carried = "held", {replica: "held"}

    await lose_the_holder(takeover_stack, SESSION)

    assert [name for name in REPLICAS if not takeover_stack.process(name).is_running()] == [replica]
    assert restarted == [replica]


@pytest.mark.parametrize("left", [None, "of the next holder"])
async def test_a_kill_after_the_hold_ended_is_no_lost_holder(
    takeover_stack: TaiStack, holds: Holds, monkeypatch: pytest.MonkeyPatch, left: str | None
) -> None:
    holds.recorded, holds.carried = "held", {"serve-a": "held"}
    kill = takeover_stack.kill

    def killed_past_the_hold(name: str) -> None:
        holds.recorded = left
        kill(name)

    monkeypatch.setattr(takeover_stack, "kill", killed_past_the_hold)

    with pytest.raises(RuntimeError, match=f"session {SESSION} lost no holder with serve-a"):
        await kill_the_holder(takeover_stack, SESSION)


@pytest.mark.parametrize("replica", REPLICAS)
def test_the_worker_the_engine_ended_is_the_one_respawned(
    takeover_stack: TaiStack, restarted: list[str], replica: str
) -> None:
    takeover_stack.kill(replica)

    respawn_after_the_engine_ended_it(takeover_stack)

    assert restarted == [replica]


@pytest.mark.parametrize("process", BACKEND_PROCESSES)
def test_a_backend_process_the_engine_ended_is_the_one_respawned(
    routes_stack: TaiStack, monkeypatch: pytest.MonkeyPatch, process: str
) -> None:
    restarted: list[str] = []
    monkeypatch.setattr(routes_stack, "restart", restarted.append)
    routes_stack.kill(process)

    respawn_after_the_engine_ended_it(routes_stack)

    assert restarted == [process]


async def test_a_holder_is_not_looked_up_where_a_backend_process_may_be_it(routes_stack: TaiStack) -> None:
    with pytest.raises(
        RuntimeError, match=r"'session-routes' stack runs \['backend', 'backend-beat'\], which may hold"
    ):
        await holding_process(routes_stack, SESSION)


def test_the_worker_log_helpers_read_the_named_process_s_log(takeover_stack: TaiStack) -> None:
    log = takeover_stack.process("serve-b").log_path
    log.write_bytes(b"before\n")

    offset = worker_log_size(takeover_stack, "serve-b")
    with log.open("ab") as written:
        written.write(b"after\n")

    assert (offset, worker_log_since(takeover_stack, "serve-b", offset)) == (7, "after\n")
