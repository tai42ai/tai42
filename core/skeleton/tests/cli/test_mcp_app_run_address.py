"""The address of a served run: bound before the run begins, served on, and left alone where the start is refused."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import click
import pytest
import uvicorn
from tai42_kit.time_testing import poll_until
from uvicorn.config import STARTUP_FAILURE
from uvicorn.importer import ImportFromStringError

import tai42_skeleton.cli.mcp_app as mcp_app

from .conftest import _defaults

pytestmark = pytest.mark.usefixtures(
    "log_record_factory_restored", "own_multiproc_dir", "bus_configured", "free_default_port"
)


@contextmanager
def _listening(family: socket.AddressFamily, address: str | tuple[str, int]) -> Iterator[socket.socket]:
    with socket.socket(family, socket.SOCK_STREAM) as server:
        server.bind(address)
        server.listen(1)
        yield server


@pytest.fixture
def running_servers_metrics() -> Path:
    """A counter file a running server of this deployment writes to."""
    from tai42_skeleton.routers.metrics_settings import metrics_settings

    directory = Path(metrics_settings().prometheus_multiproc_dir)
    directory.mkdir(parents=True, exist_ok=True)
    counters = directory / "counter_1.db"
    counters.write_bytes(b"counted")
    return counters


@pytest.fixture
def refused_bind_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's bind exits the process with its unbound socket still open; close it, as the process stays."""
    bind_socket = uvicorn.Config.bind_socket

    def bind(config: uvicorn.Config) -> socket.socket:
        try:
            return bind_socket(config)
        except SystemExit as refused:
            *_, (frame, _line) = traceback.walk_tb(refused.__traceback__)
            frame.f_locals["sock"].close()
            raise

    monkeypatch.setattr(uvicorn.Config, "bind_socket", bind)


def _refuse_any_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_app, "_run_one_process", lambda *a, **kw: pytest.fail("the start was not refused"))
    monkeypatch.setattr(mcp_app, "run_workers", lambda *a, **kw: pytest.fail("the start was not refused"))
    monkeypatch.setattr(mcp_app, "run_debug", lambda *a, **kw: pytest.fail("the start was not refused"))


@pytest.mark.usefixtures("refused_bind_closed")
@pytest.mark.parametrize(
    ("host", "workers"),
    [("127.0.0.1", 1), ("0.0.0.0", 1), ("localhost", 1), ("127.0.0.1", 2), ("0.0.0.0", 2), ("localhost", 2), ("::", 2)],
)
def test_a_start_on_a_port_in_use_is_refused_and_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path, host: str, workers: int
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    _refuse_any_launch(monkeypatch)
    with _listening(socket.AF_INET, ("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with pytest.raises(SystemExit) as refused:
            mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=workers, stateless_http=True)
    assert refused.value.code == STARTUP_FAILURE
    assert running_servers_metrics.read_bytes() == b"counted"


@pytest.mark.usefixtures("refused_bind_closed")
@pytest.mark.parametrize("workers", [1, 2])
def test_a_start_on_the_port_of_a_server_still_booting_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path, workers: int
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    _refuse_any_launch(monkeypatch)
    config_kwargs = mcp_app._build_serve_config(None, "127.0.0.1", 0, {})
    (booting,) = mcp_app._refuse_unservable_config(config_kwargs, workers, in_process=workers == 1)
    with booting:
        host, port = booting.getsockname()
        with pytest.raises(SystemExit) as refused:
            mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=workers, stateless_http=True)
    assert refused.value.code == STARTUP_FAILURE
    assert running_servers_metrics.read_bytes() == b"counted"


def test_a_start_on_the_unix_path_of_a_server_still_booting_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path, uds_dir: Path
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    _refuse_any_launch(monkeypatch)
    host, port = _defaults()
    path = str(uds_dir / "booting.sock")
    config_kwargs = mcp_app._build_serve_config(path, host, port, {})
    (booting,) = mcp_app._refuse_unservable_config(config_kwargs, 1, in_process=True)
    with booting, pytest.raises(click.BadParameter, match="already running"):
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1, uds=path)
    assert os.path.exists(path)
    assert running_servers_metrics.read_bytes() == b"counted"


def test_a_start_on_a_live_unix_socket_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path, uds_dir: Path
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    _refuse_any_launch(monkeypatch)
    host, port = _defaults()
    path = str(uds_dir / "live.sock")
    with (
        _listening(socket.AF_UNIX, path),
        pytest.raises(click.BadParameter, match="already running"),
    ):
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1, uds=path)
    assert running_servers_metrics.read_bytes() == b"counted"


@contextmanager
def _bound_sockets(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> Iterator[list[socket.socket]]:
    """The sockets a start binds, the bind noted in ``events`` beside the metrics wipe."""
    import tai42_skeleton.routers.prometheus as prom

    bound: list[socket.socket] = []
    refuse_unservable_config = mcp_app._refuse_unservable_config
    wipe = prom.wipe_prometheus_multiproc_dir

    def bind(*args: Any, **kwargs: Any) -> list[socket.socket]:
        events.append("bind")
        bound.extend(refuse_unservable_config(*args, **kwargs))
        return bound

    def wiped() -> str:
        events.append("wipe")
        return wipe()

    with monkeypatch.context() as patched:
        patched.setattr(mcp_app, "_refuse_unservable_config", bind)
        patched.setattr(prom, "wipe_prometheus_multiproc_dir", wiped)
        yield bound


@pytest.mark.parametrize("unix", [False, True], ids=["tcp", "unix"])
@pytest.mark.parametrize(
    ("run_mode", "workers", "reload"),
    [("", 1, False), ("", 2, False), ("", 1, True), ("", 2, True), ("debug", 1, False)],
    ids=["one process", "workers", "reload", "reload over workers", "debug"],
)
def test_a_run_serves_on_the_socket_bound_before_the_metrics_wipe(
    monkeypatch: pytest.MonkeyPatch, uds_dir: Path, run_mode: str, workers: int, reload: bool, unix: bool
) -> None:
    monkeypatch.setenv("TAI_RUN_MODE", run_mode)
    events: list[str] = []
    served: list[tuple[socket.socket, bool]] = []

    def serve(sockets: list[socket.socket]) -> None:
        events.append("serve")
        served.extend((sock, sock.fileno() >= 0) for sock in sockets)

    def run(server: uvicorn.Server, sockets: list[socket.socket]) -> None:
        serve(sockets)
        server.started = True

    async def serve_debug(server: uvicorn.Server, sockets: list[socket.socket]) -> None:
        serve(sockets)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    monkeypatch.setattr(uvicorn.Server, "serve", serve_debug)
    monkeypatch.setattr(mcp_app, "run_workers", lambda target, **kw: serve([kw["sock"]]))
    host, port = _defaults()
    path = str(uds_dir / "tai.sock") if unix else None

    with _bound_sockets(monkeypatch, events) as bound:
        rc = mcp_app.run_mcp_app(
            "m.yaml",
            "http",
            host,
            port,
            workers=workers,
            uds=path,
            stateless_http=True,
            uvicorn_kwargs={"reload": reload},
        )

    assert rc == 0
    assert events == ["bind", "wipe", "serve"]
    assert served == [(bound[0], True)]
    assert bound[0].fileno() == -1
    assert path is None or not os.path.exists(path)


@pytest.mark.parametrize("debug", [False, True], ids=["one process", "debug"])
def test_a_stop_signal_leaves_no_unix_path(monkeypatch: pytest.MonkeyPatch, uds_dir: Path, debug: bool) -> None:
    """The path is gone before the server raises the signal again, which ends a real run there."""
    monkeypatch.setenv("TAI_RUN_MODE", "debug" if debug else "")
    host, port = _defaults()
    path = str(uds_dir / "tai.sock")
    left: list[bool] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        assert (await receive())["type"] == "lifespan.startup"
        assert os.path.exists(path)
        await send({"type": "lifespan.startup.complete"})
        signal.raise_signal(signal.SIGTERM)
        await receive()
        await send({"type": "lifespan.shutdown.complete"})

    monkeypatch.setattr(mcp_app, "create_app", lambda: app)
    ends_the_process = signal.signal(signal.SIGTERM, lambda *_: left.append(os.path.exists(path)))
    try:
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1, uds=path)
    finally:
        signal.signal(signal.SIGTERM, ends_the_process)
    assert left == [False]


def test_a_run_removes_its_unix_path_once(uds_dir: Path) -> None:
    """A later start may bind the path while the server that removed it is still draining."""
    path = uds_dir / "tai.sock"
    path.touch()
    bound = mcp_app.BoundSockets([socket.socket()], str(path))
    bound.remove_path()
    assert not path.exists()
    path.touch()
    bound.close()
    assert path.exists()
    assert bound.socks[0].fileno() == -1


def test_a_run_that_fails_after_its_bind_leaves_no_socket(monkeypatch: pytest.MonkeyPatch, uds_dir: Path) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)

    def refused(*_args: Any) -> None:
        raise PermissionError("the metrics directory")

    monkeypatch.setattr(mcp_app, "_begin_run", refused)
    host, port = _defaults()
    path = str(uds_dir / "tai.sock")
    with _bound_sockets(monkeypatch, []) as bound, pytest.raises(PermissionError):
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1, uds=path)
    assert bound[0].fileno() == -1
    assert not os.path.exists(path)


@pytest.mark.parametrize("started", [True, False])
def test_one_process_interrupted_ends_normally_only_where_it_had_started(
    monkeypatch: pytest.MonkeyPatch, started: bool
) -> None:
    def interrupted(server: uvicorn.Server, sockets: list[socket.socket]) -> None:
        server.started = started
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn.Server, "run", interrupted)
    host, port = _defaults()
    if started:
        assert mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1) == 0
        return
    with pytest.raises(SystemExit) as failed:
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1)
    assert failed.value.code == STARTUP_FAILURE


def test_a_start_in_an_unknown_run_mode_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path
) -> None:
    monkeypatch.setenv("TAI_RUN_MODE", "production")
    host, port = _defaults()
    with pytest.raises(click.ClickException, match="not a recognized run mode"):
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1)
    assert running_servers_metrics.read_bytes() == b"counted"


@pytest.mark.parametrize("run_mode", ["", "debug"])
@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize(
    "option",
    [
        {"log_levle": "info"},
        {"log_level": "loud"},
        {"log_config": "absent.yaml"},
        {"ssl_certfile": "absent.pem"},
        {"ssl_keyfile": "absent.pem"},
        {"http": "httptool"},
        {"ws": "wsprot"},
        {"loop": "uvlop"},
        {"lifespan": "of"},
        {"fd": 1_000_000},
    ],
    ids=lambda option: next(iter(option)),
)
def test_a_start_with_an_option_the_server_refuses_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch,
    running_servers_metrics: Path,
    run_mode: str,
    workers: int,
    option: dict[str, Any],
) -> None:
    monkeypatch.setenv("TAI_RUN_MODE", run_mode)
    _refuse_any_launch(monkeypatch)
    with pytest.raises(
        (
            TypeError,
            KeyError,
            FileNotFoundError,
            AssertionError,
            ImportFromStringError,
            SystemExit,
            OSError,
        )
    ):
        mcp_app.run_mcp_app(
            "m.yaml", "http", "127.0.0.1", 0, workers=workers, stateless_http=True, uvicorn_kwargs=option
        )
    assert running_servers_metrics.read_bytes() == b"counted"


@pytest.mark.usefixtures("refused_bind_closed")
@pytest.mark.parametrize("workers", [1, 2])
def test_a_start_on_an_address_this_machine_does_not_hold_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path, workers: int
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    _refuse_any_launch(monkeypatch)
    with pytest.raises(SystemExit) as refused:
        mcp_app.run_mcp_app("m.yaml", "http", "192.0.2.1", 0, workers=workers, stateless_http=True)
    assert refused.value.code == STARTUP_FAILURE
    assert running_servers_metrics.read_bytes() == b"counted"


@pytest.mark.usefixtures("refused_bind_closed")
def test_a_start_on_a_unix_path_in_no_directory_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch, running_servers_metrics: Path, uds_dir: Path
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    _refuse_any_launch(monkeypatch)
    host, port = _defaults()
    with pytest.raises(SystemExit) as refused:
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1, uds=str(uds_dir / "absent" / "tai.sock"))
    assert refused.value.code == STARTUP_FAILURE
    assert running_servers_metrics.read_bytes() == b"counted"


def test_an_app_dir_is_importable_and_is_no_option_of_the_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    recorded: list = []
    monkeypatch.setattr(mcp_app, "_run_one_process", lambda config_kwargs, sock: recorded.append(config_kwargs))
    mcp_app.run_mcp_app("m.yaml", "http", "127.0.0.1", 0, workers=1, uvicorn_kwargs={"app_dir": str(tmp_path)})
    assert sys.path[0] == str(tmp_path)
    assert "app_dir" not in recorded[0]


def test_a_start_handed_an_open_socket_serves_on_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_RUN_MODE", raising=False)
    served: list = []
    monkeypatch.setattr(mcp_app, "_run_one_process", lambda kwargs, bound: served.append(bound.socks[0].getsockname()))
    with _listening(socket.AF_INET, ("127.0.0.1", 0)) as server:
        host, port = server.getsockname()
        mcp_app.run_mcp_app("m.yaml", "http", host, port, workers=1, uvicorn_kwargs={"fd": server.fileno()})
        assert served == [(host, port)]
        assert server.getsockname() == (host, port)


def _free_port() -> int:
    with socket.socket(socket.AF_INET6) as probe:
        probe.bind(("::", 0))
        return probe.getsockname()[1]


async def _answer(scope: Any, receive: Any, send: Any) -> None:
    await receive()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


# The loopback address of each wildcard's family, which a server on the wildcard answers at.
_LOOPBACK_OF = {"0.0.0.0": "127.0.0.1", "::": "::1"}


def _served_addresses(host: str, port: int, loop: str, *, before_the_boot: bool) -> list[tuple[str, int]]:
    """The addresses a server in this process listens on for ``host``, each of which answered a request.

    The sockets are bound ``before_the_boot`` as a start binds them, or by the server itself.
    """
    kwargs: dict[str, Any] = {"host": host, "port": port, "loop": loop, "lifespan": "off", "log_config": None}
    bound = mcp_app._refuse_unservable_config(kwargs, 1, in_process=True) if before_the_boot else None
    config = uvicorn.Config(_answer, **kwargs)
    server = uvicorn.Server(config)
    addresses: list[tuple[str, int]] = []

    async def serve() -> None:
        serving = asyncio.create_task(server.serve(bound))
        await poll_until(lambda: server.started)
        for sock in [sock for listener in server.servers for sock in listener.sockets]:
            address = sock.getsockname()[:2]
            reader, writer = await asyncio.open_connection(_LOOPBACK_OF.get(address[0], address[0]), address[1])
            writer.write(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            assert (await reader.read()).startswith(b"HTTP/1.1 200")
            writer.close()
            addresses.append(address)
        server.should_exit = True
        await serving

    asyncio.run(serve(), loop_factory=config.get_loop_factory())
    return sorted(addresses)


@pytest.mark.parametrize("loop", ["uvloop", "asyncio"])
@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "", "::"])
def test_a_start_with_one_process_listens_where_the_server_itself_would(
    host: str, loop: str, caplog: pytest.LogCaptureFixture
) -> None:
    port = _free_port()
    of_the_server = _served_addresses(host, port, loop, before_the_boot=False)
    caplog.clear()
    with caplog.at_level("INFO"):
        assert _served_addresses(host, port, loop, before_the_boot=True) == of_the_server
    shown = f"[{host}]" if ":" in host else host
    assert f"Uvicorn running on http://{shown}:{port} (Press CTRL+C to quit)" in caplog.messages


@pytest.mark.parametrize("loop", ["uvloop", "asyncio"])
def test_one_process_listens_on_the_ipv6_addresses_beside_a_program_on_ipv4(loop: str) -> None:
    with _listening(socket.AF_INET, ("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        assert _served_addresses("::", port, loop, before_the_boot=True) == [("::", port)]


def test_one_process_listens_on_the_address_of_a_name_that_has_no_ipv4_one(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = socket.getaddrinfo

    def addresses(host: Any, *args: Any, **kwargs: Any) -> Any:
        return lookup("::1" if host == "ipv6-only" else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    port = _free_port()
    assert _served_addresses("ipv6-only", port, "asyncio", before_the_boot=True) == [("::1", port)]
