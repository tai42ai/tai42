"""Fixtures shared by the harness's own tests."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from tai42_e2e import ports
from tai42_e2e._threaded import ThreadedServer

#: The login key the stand-in target asks for.
TARGET_KEY = "sk-target-test"

#: The kinds the stand-in target reports.
TARGET_KINDS = [
    {"kind": "storage", "state": "active", "plugin": "tai42_storage_local", "detail": "LocalStorage"},
    {"kind": "channels", "state": "active", "plugin": None, "detail": "channels: web, relay"},
    {"kind": "config", "state": "default", "plugin": None, "detail": "mode: file"},
    {"kind": "accounts", "state": "off", "plugin": None, "detail": "no accounts provider registered"},
]


@pytest.fixture
def inner_pytest(tmp_path: Path) -> Callable[..., str]:
    """Run a test module's source under pytest in a process of its own, with this plugin by its entry point,
    and give the console output."""

    def run(test: str, *args: str) -> str:
        (tmp_path / "test_inner.py").write_text(test)
        (tmp_path / "pytest.ini").write_text("[pytest]\n")
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(tmp_path), *args],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=90,
            check=False,
        ).stdout

    return run


@pytest.fixture
def target_url() -> Iterator[str]:
    """A stand-in for a running stack: ``/health``, and ``/api/system/kinds`` behind the key."""
    app = FastAPI()

    @app.get("/health")
    def health() -> PlainTextResponse:
        return PlainTextResponse("OK")

    @app.get("/api/system/kinds")
    def kinds(request: Request) -> JSONResponse:
        if request.headers.get("authorization") != f"Bearer {TARGET_KEY}":
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return JSONResponse({"data": TARGET_KINDS})

    port = ports.allocate_port()
    try:
        with ThreadedServer(app, "127.0.0.1", port):
            yield f"http://127.0.0.1:{port}"
    finally:
        ports.release_port(port)
