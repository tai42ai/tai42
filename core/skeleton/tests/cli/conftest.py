"""Shared fixtures and fakes for the CLI tests.

``_restore_environ`` keeps the launcher's direct ``os.environ`` writes hermetic and
``log_record_factory_restored`` its process-scope redactor install; the fakes stand in
for the app, its lifespan, and uvicorn so the MCP-serve launch paths run without a real
server; ``spec`` / ``api_routes`` / ``_operation`` back the OpenAPI emission tests.
"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic.json_schema import JsonSchemaMode
from tai42_kit.logging import redaction as kit_redaction
from tai42_kit.unix_socket_testing import unix_socket_dir_at

import tai42_skeleton.cli.mcp_app as mcp_app
from tai42_skeleton.app.boot_rules import SERVE_WORKERS_VAR
from tai42_skeleton.app.lifecycle.exit_drain import ExitDrain
from tai42_skeleton.app.route_registry import RouteMetadata, load_api_routes
from tai42_skeleton.cli.openapi import (
    _component_schemas,
    _ComponentSchemas,
    _openapi_path,
    _route_model_modes,
    build_openapi_spec,
)


def schemas_for_pairs(
    pairs: list[tuple[type[BaseModel], JsonSchemaMode]], components: dict | None = None
) -> tuple[_ComponentSchemas, dict]:
    """Build the emitter's schema resolver from explicit ``(model, mode)`` pairs and
    populate a components dict, for the per-operation builder unit tests. Returns
    ``(schemas, components)``."""
    components = {} if components is None else components
    return _component_schemas(pairs, components), components


def schemas_for(metas: list[RouteMetadata], components: dict | None = None) -> tuple[_ComponentSchemas, dict]:
    """Build the resolver over the ``(model, mode)`` pairs the given routes reference and
    populate a components dict. Returns ``(schemas, components)``."""
    return schemas_for_pairs(sorted(_route_model_modes(metas), key=lambda p: (p[0].__qualname__, p[1])), components)


@pytest.fixture
def log_record_factory_restored() -> Iterator[None]:
    """Save/restore the process-global record factory and its monotonic redaction scope around the test: the CLI
    seams install the connector-secret redactor at process scope, so one test's install does not leak onward."""
    saved_factory = logging.getLogRecordFactory()
    saved_scope = kit_redaction._SCOPE
    try:
        yield
    finally:
        logging.setLogRecordFactory(saved_factory)
        kit_redaction._SCOPE = saved_scope


def record_handler(handlers: dict[str, object], func: Callable[..., Any]) -> Callable[..., Any]:
    """Record ``func`` in ``handlers`` under its ``module.qualname`` key; return it unchanged, as a decorator does."""
    handlers[f"{func.__module__}.{func.__qualname__}"] = func
    return func


@pytest.fixture(autouse=True)
def _fastmcp_followed_by_no_later_reset(fastmcp_followed_by_no_later_reset: None) -> None:
    """The CLI doors register the CLI process's state on the test process."""


@pytest.fixture(autouse=True)
def _restore_environ() -> Iterator[None]:
    saved = os.environ.copy()
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


_HTTP_SCOPE = {
    "type": "http",
    "http_version": "1.1",
    "method": "GET",
    "path": "/",
    "raw_path": b"/",
    "query_string": b"",
    "headers": [],
    "scheme": "http",
    "server": ("testserver", 80),
    "client": ("testclient", 1234),
}


# --- fakes for the app / manifest seams -----------------------------------


class _FakeConfigManager:
    def __init__(self, raise_on_read: bool = False) -> None:
        self.raise_on_read = raise_on_read

    def read_manifest(self) -> dict:
        if self.raise_on_read:
            raise RuntimeError("manifest read failed")
        return {}


class _FakeInnerApp:
    """ASGI stand-in for ``app.http_app()`` / ``app.sse_app()``."""

    def __init__(self, *, raise_on_call: bool = False, with_lifespan: bool = True) -> None:
        self.raise_on_call = raise_on_call
        self.lifespan_entered = False
        self.calls = 0
        if with_lifespan:
            # Mirrors ``StarletteWithLifespan.lifespan`` (a callable taking the app
            # and returning the lifespan context manager), which the worker enters.
            self.lifespan = self._lifespan_context

    @asynccontextmanager
    async def _lifespan_context(self, _app):
        self.lifespan_entered = True
        yield

    async def __call__(self, scope, receive, send) -> None:
        self.calls += 1
        if self.raise_on_call:
            raise RuntimeError("inner boom")
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})


class _FakeLifecycle:
    """Records reload-handler registrations by their ``module.qualname`` key, so a
    test can assert ``register_cli_process_state`` wired ``apply_logging_settings`` on reload,
    and stands in for the cold-boot manifest read the door delegates here — mirroring
    the real seam, it reads through the config manager so a failing read still
    propagates."""

    def __init__(self, config_manager: _FakeConfigManager) -> None:
        self.reload_handlers: dict[str, object] = {}
        self._config_manager = config_manager

    def on_reload(self, func):
        return record_handler(self.reload_handlers, func)

    async def read_boot_manifest(self, *, kind=None):
        self._config_manager.read_manifest()
        return SimpleNamespace()


class _FakeApp:
    def __init__(self, inner: _FakeInnerApp, *, raise_on_read: bool = False) -> None:
        self.inner = inner
        # The config manager is reached through the ``config`` facet namespace.
        self.config = SimpleNamespace(config_manager=_FakeConfigManager(raise_on_read=raise_on_read))
        # The CLI seams register the root-logger reload handler through the app's
        # lifecycle; the recorder captures it without a real lifecycle.
        self.lifecycle = _FakeLifecycle(self.config.config_manager)
        # The exit drain the serve exit declares the server's graceful-shutdown cap on.
        self.exit_drain = ExitDrain()
        # The reasons the host reported a stop's start for, in order.
        self.stops_began: list[str] = []
        # The boot env handlers, recorded by their ``module.qualname`` key like the reload ones.
        self.boot_env_handlers: dict[str, object] = {}
        self.http_called = False
        self.http_stateless: bool | None = None
        self.sse_called = False
        self.run_async_transport: str | None = None

    def stop_began(self, reason: str) -> bool:
        self.stops_began.append(reason)
        return True

    def _on_boot_env_applied(self, func):
        return record_handler(self.boot_env_handlers, func)

    @asynccontextmanager
    async def app_context(self, manifest):
        # Mirror the real app_context: install boot epoch 0's core so the worker
        # lifespan reads the epoch and attaches the serving app, and drop it on exit.
        from tai42_skeleton.app import epoch

        epoch.install_boot_core(SimpleNamespace())  # type: ignore[arg-type]
        try:
            yield
        finally:
            await epoch.clear_epoch()

    def http_app(self, stateless_http: bool | None = None) -> _FakeInnerApp:
        self.http_called = True
        self.http_stateless = stateless_http
        return self.inner

    def sse_app(self) -> _FakeInnerApp:
        self.sse_called = True
        return self.inner

    async def run_async(self, transport: str) -> None:
        self.run_async_transport = transport


@pytest.fixture
def patch_app_seam(monkeypatch: pytest.MonkeyPatch):
    """Install a fake ``app``; its ``lifecycle.read_boot_manifest`` stands in for the
    cold-boot manifest read the door delegates there."""

    def _install(app: _FakeApp) -> _FakeApp:
        # The launcher obtains the app via the deferred factory ``instance.build_app``.
        monkeypatch.setattr(mcp_app.instance, "build_app", lambda: app)
        return app

    return _install


@pytest.fixture(autouse=True)
def serve_exit_arms(monkeypatch: pytest.MonkeyPatch) -> list[tuple[ExitDrain, Callable[[str], object]]]:
    """Record each arming of the serve exit, by the exit drain and the stop-began callback it was armed with.

    These launch paths run outside a uvicorn server's signal capture, which the arming needs.
    """
    arms: list[tuple[ExitDrain, Callable[[str], object]]] = []

    def _arm(exit_drain: ExitDrain, stop_began: Callable[[str], object]) -> None:
        arms.append((exit_drain, stop_began))

    monkeypatch.setattr(mcp_app, "arm_serve_exit", _arm)
    return arms


# --- create_app: worker lifespan + dispatch -------------------------------


class _FakeUvicorn:
    """Stands in for uvicorn: records the ``Config`` kwargs and, on ``serve``, loads the app as uvicorn does."""

    def __init__(self) -> None:
        self.config_kwargs: dict | None = None
        self.loaded_app: object | None = None
        self.served = False
        self.sockets: list[socket.socket] | None = None

    def Config(self, **kwargs):
        self.config_kwargs = kwargs
        return ("config", kwargs)

    def Server(self, config, bound):
        outer = self
        _, kwargs = config

        class _Server:
            async def serve(self, sockets: list[socket.socket] | None = None) -> None:
                outer.sockets = sockets
                outer.loaded_app = kwargs["app"]() if kwargs.get("factory") else kwargs["app"]
                outer.served = True

        return _Server()


@pytest.fixture
def own_multiproc_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Point the multiproc dir at this test's own tmp dir.

    The serve paths run the launcher's real wipe, which deletes the configured
    multiproc dir. Aimed at the test process's own dir, it would delete the per-pid
    files the counters this process already opened keep writing to, so their
    later increments would reach no file a scrape or the health watch reads.
    """
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "prometheus"))
    reset_all_settings()
    try:
        yield
    finally:
        reset_all_settings()


@pytest.fixture
def bus_configured(monkeypatch: pytest.MonkeyPatch):
    """These serve-path tests exercise multi-worker runs, which the boot rules require
    the worker bus for. Report it configured so the launch wiring under test runs
    (nothing here opens a real bus — the servers are faked).
    The worker count a run stamps is restored after each test, so no later test counts
    this test's workers."""
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("TAI_BUS_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv(SERVE_WORKERS_VAR, "")
    monkeypatch.delenv(SERVE_WORKERS_VAR)
    reset_all_settings()
    try:
        yield
    finally:
        reset_all_settings()


@pytest.fixture
def free_default_port(monkeypatch: pytest.MonkeyPatch, bus_configured: None) -> None:
    """The default port is one the system picks, so no server of this host makes a start refused."""
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("APP_ARGS_PORT", "0")
    reset_all_settings()


def _defaults() -> tuple[str, int]:
    settings = mcp_app.app_args_settings()
    return settings.host, settings.port


def _stale_uds_socket(path: str) -> None:
    """Create a socket-typed path with no listener — a connect refuses it."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(path)  # the filesystem entry persists; nothing is listening on it


@pytest.fixture
def uds_dir(tmp_path: Path) -> Iterator[Path]:
    """The test's ``tmp_path`` as a CWD-relative directory to bind unix sockets in."""
    with unix_socket_dir_at(tmp_path) as directory:
        yield directory


@pytest.fixture(scope="module")
def spec() -> dict:
    return build_openapi_spec()


@pytest.fixture(scope="module")
def api_routes() -> list[RouteMetadata]:
    return load_api_routes()


def _operation(spec: dict, meta: RouteMetadata, method: str) -> dict:
    # Normalize the Starlette path to its OpenAPI form exactly as the emitter does
    # (dropping the ``:path`` converter from any param), so a ``{name:path}`` route
    # is matched however it is named.
    oapath = _openapi_path(meta.path)
    assert oapath in spec["paths"], f"route {meta.path} missing from spec"
    op = spec["paths"][oapath].get(method.lower())
    assert op is not None, f"{method} {meta.path} missing from spec"
    return op


class InstalledRowsStore:
    """An install store listing ``rows``; each listing is recorded in ``events`` as ``store:list``."""

    def __init__(self, rows: list[Any], events: list[str]) -> None:
        self._rows = rows
        self._events = events

    async def list_installed(self) -> list[Any]:
        self._events.append("store:list")
        return self._rows
