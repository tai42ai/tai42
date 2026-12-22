"""Harness self-test: the port heal checks every port it hands out and reports the holders it read.

The served process is a small listener on its ``--port``, spawned for real; no stack is booted.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from tai42_e2e import port_ownership, ports, spawning
from tai42_e2e.manifests import build_minimal_stack
from tai42_e2e.port_ownership import PORT_OWNERSHIP_ATTEMPTS
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import _ProcSpec
from tai42_e2e.variants import resolve_variants

from ._resources_support import UNSERVED_BROKER_URL, never_booted_resources

if TYPE_CHECKING:
    from tai42_e2e import Infra

pytestmark = pytest.mark.needs("no-stack")

_LISTENS = """
import socket, sys, time
sock = socket.socket()
sock.bind(("127.0.0.1", int(sys.argv[2])))
sock.listen()
time.sleep(600)
"""

_LISTENS_BESIDE_A_CHILD_IN_ANOTHER_SESSION = """
import socket, subprocess, sys, time
sock = socket.socket()
sock.bind(("127.0.0.1", int(sys.argv[2])))
child = subprocess.Popen(["sleep", "600"], pass_fds=[sock.fileno()], start_new_session=True)
print(child.pid, flush=True)
sock.listen()
time.sleep(600)
"""

_EXITS_ON_A_BIND_ERROR = "print('[Errno 98] address already in use')"

_EXITS_FOR_ITS_OWN_REASON_AFTER_ONE_BIND_ERROR = """
import pathlib
refused = pathlib.Path("refused")
print("missing secret" if refused.exists() else "[Errno 98] address already in use")
refused.touch()
"""

type Serve = Callable[[str, int], TaiStack]


@pytest.fixture
def serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Serve]:
    """Spawn a program as the stack's ``serve``, its first ``seized`` ports held by this test's process."""
    settings = HarnessSettings()
    infra = cast("Infra", SimpleNamespace(settings=settings, variants=resolve_variants(settings)))
    resources = never_booted_resources(
        connectors_kek="k", connectors_state_hmac_key="h", broker_url=UNSERVED_BROKER_URL
    )
    stack = TaiStack(build_minimal_stack(resources, infra.variants), infra, resources, tmp_path)
    holders: list[socket.socket] = []
    allocate = ports.allocate_port

    def _serve(program: str, seized: int) -> TaiStack:
        def _allocate() -> int:
            port = allocate()
            if len(holders) < seized:
                holder = socket.create_server(("127.0.0.1", port))
                holders.append(holder)
            return port

        monkeypatch.setattr(ports, "allocate_port", _allocate)
        stack.app_ports = [ports.allocate_port()]
        stack.allocated_ports.extend(stack.app_ports)
        argv = [sys.executable, "-c", program, "--port", str(stack.app_ports[0])]
        env = {"PATH": os.environ["PATH"]}
        spawning.spawn(
            stack, _ProcSpec(name="serve", argv=argv, cwd=tmp_path, env=env, log_path=tmp_path / "serve.log")
        )
        return stack

    yield _serve
    for handle in stack.procs.values():
        handle.terminate()
    for holder in holders:
        holder.close()
    for port in stack.allocated_ports:
        ports.release_port(port)


def test_the_last_reallocated_port_is_served_from(serve: Serve) -> None:
    stack = serve(_LISTENS, PORT_OWNERSHIP_ATTEMPTS)

    port_ownership.ensure_own_ports(stack)

    assert ports.listening_pids(stack.app_ports[0]) == [stack.procs["serve"].pid]


def test_the_refusal_names_the_holder_read_on_the_last_port(serve: Serve) -> None:
    stack = serve(_LISTENS, PORT_OWNERSHIP_ATTEMPTS + 1)

    with pytest.raises(RuntimeError) as refused:
        port_ownership.ensure_own_ports(stack)

    assert str(refused.value).endswith(
        f"after {PORT_OWNERSHIP_ATTEMPTS} re-allocations — port {stack.app_ports[0]} held by "
        f"foreign pid(s) {os.getpid()}"
    )


def test_a_bind_error_on_a_port_nothing_holds_names_no_holder(serve: Serve) -> None:
    stack = serve(_EXITS_ON_A_BIND_ERROR, 0)

    with pytest.raises(RuntimeError) as refused:
        port_ownership.ensure_own_ports(stack)

    assert str(refused.value).endswith(f"port {stack.app_ports[0]} refused its bind and nothing listens on it now")


def test_a_bind_error_of_an_earlier_life_is_not_the_current_one_s(
    serve: Serve, caplog: pytest.LogCaptureFixture
) -> None:
    stack = serve(_EXITS_FOR_ITS_OWN_REASON_AFTER_ONE_BIND_ERROR, 0)

    with caplog.at_level(logging.WARNING, logger=port_ownership.__name__):
        port_ownership.ensure_own_ports(stack)

    assert caplog.text.count("re-allocating and respawning") == 1
    assert stack.procs["serve"].log_path.read_text().splitlines() == [
        "[Errno 98] address already in use",
        "missing secret",
    ]


def test_only_the_pids_outside_the_process_s_session_are_called_foreign(
    serve: Serve, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(port_ownership, "PORT_OWNERSHIP_ATTEMPTS", 1)
    stack = serve(_LISTENS_BESIDE_A_CHILD_IN_ANOTHER_SESSION, 0)
    log = stack.procs["serve"].log_path
    try:
        with caplog.at_level(logging.WARNING, logger=port_ownership.__name__), pytest.raises(RuntimeError) as refused:
            port_ownership.ensure_own_ports(stack)

        first, last = log.read_text().split()
        assert f"held by foreign pid(s) {first})" in caplog.text
        assert str(refused.value).endswith(f"held by foreign pid(s) {last}")
    finally:
        for pid in log.read_text().split():
            os.kill(int(pid), 9)
