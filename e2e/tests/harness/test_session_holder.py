"""Harness self-test: the session sets' worker helpers act on a process the take-over stack spawns.

The take-over stack is rendered and spawned without starting a process, so its process names are the ones a boot
gives; the helpers read the worker holding a session the sets open through the default client.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from tai42_e2e import StackResources, port_ownership, ports, readiness, spawning
from tai42_e2e.manifests import build_sessions_takeover_stack
from tai42_e2e.procs import ProcessHandle
from tai42_e2e.session_driving import holding_process, worker_log_since, worker_log_size
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import Topology
from tai42_e2e.variants import resolve_variants

if TYPE_CHECKING:
    from tai42_e2e import Infra
    from tai42_e2e.topology import _ProcSpec

pytestmark = pytest.mark.needs("no-stack")


def _resources() -> StackResources:
    return StackResources(
        redis_idx=1,
        redis_url="redis://127.0.0.1:6379/1",
        probe_redis_url="redis://127.0.0.1:6379/0",
        pg_host="127.0.0.1",
        pg_port=5432,
        pg_user="postgres",
        pg_password="postgres",
        pg_db="tai42_e2e_probe",
        storage_root="/tmp/e2e-storage",
        connectors_kek="k",
        connectors_state_hmac_key="h",
    )


def _spawned_unstarted(stack: TaiStack, spec: _ProcSpec) -> None:
    """Record the process a boot spawns, its handle never started."""
    stack.specs[spec.name] = spec
    stack.procs[spec.name] = ProcessHandle(
        name=spec.name, argv=spec.argv, cwd=spec.cwd, env=spec.env, log_path=spec.log_path
    )


@pytest.fixture
def takeover_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TaiStack:
    """The take-over stack as its boot spawns it, no process started."""
    settings = HarnessSettings()
    infra = cast("Infra", SimpleNamespace(settings=settings, variants=resolve_variants(settings)))
    stack = TaiStack(build_sessions_takeover_stack(_resources(), infra.variants), infra, _resources(), tmp_path)
    free = iter(range(41000, 41100))
    monkeypatch.setattr(ports, "allocate_port", lambda: next(free))
    monkeypatch.setattr(spawning, "spawn", _spawned_unstarted)
    monkeypatch.setattr(port_ownership, "ensure_own_ports", lambda _stack: None)
    monkeypatch.setattr(readiness, "wait_ready", lambda _stack: None)
    monkeypatch.setattr(stack.supervisor, "start", lambda: None)
    stack.boot()
    return stack


def test_the_take_over_stack_runs_two_replicas(takeover_stack: TaiStack) -> None:
    assert takeover_stack.config.topology is Topology.REPLICAS
    assert len(takeover_stack.app_ports) == 2


def test_the_holding_process_is_the_spawned_process_serving_the_default_client_s_port(
    takeover_stack: TaiStack,
) -> None:
    holder = holding_process(takeover_stack)

    assert holder in takeover_stack.procs
    assert takeover_stack.ports_for(holder) == [takeover_stack.port_a]


def test_the_worker_log_helpers_read_the_holding_process_s_log(takeover_stack: TaiStack) -> None:
    log = takeover_stack.process(holding_process(takeover_stack)).log_path
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"before\n")

    offset = worker_log_size(takeover_stack)
    with log.open("ab") as written:
        written.write(b"after\n")

    assert (offset, worker_log_since(takeover_stack, offset)) == (7, "after\n")
