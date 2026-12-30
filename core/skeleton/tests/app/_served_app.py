"""The assembled app served for real: ``create_app`` under uvicorn on a loopback port.

A session is driven by the pinned SDK's own MCP clients, and a single request is written
to the socket as given, so every request crosses the real ASGI stack — the access-control
middleware, the router, the sub-MCP mount and the transports — exactly as a deployment
serves it. The access-control gate is ON with the real verifier over in-memory stores: an
administrator key and a viewer key are provisioned and no route row exists, so every
transport path resolves only through the route registry's own records.

A host application that mounts the platform under a prefix (the documented embed) is
modelled by a Starlette app that mounts ``create_app`` and runs its lifespan.
"""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from sse_starlette.sse import AppStatus
from starlette.applications import Starlette
from starlette.routing import Mount
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_identity_redis.settings import redis_identity_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_skeleton import asgi
from tai42_skeleton.access_control.role_surface import VIEWER_JQ
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.sub_mcp_app import SubMcpAppRouter
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.plugins import registry as studio_registry

from .._fakes.access_control_gate import set_access_control
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)

ADMIN_KEY = "admin-raw-key"
VIEWER_KEY = "viewer-raw-key"

# The tool every served manifest registers, so a session has something to list.
TOOL_MANIFEST_ENTRY = {"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}
TOOL_NAME = "greet"

# Every test request runs under this bound: a guard that is missing lets a GET open a
# stream that never ends, which must fail the test instead of hanging it. A served test's
# request answers in at most 0.95 s (a profile apply) with the served modules running four
# at a time at load 250-275 on 20 cores.
REQUEST_TIMEOUT_S = 10.0
# How long a test waits for a reload to swap the generation: an in-process rebuild of the
# served app, measured at 1.5-5.5 s with eight served tests in parallel at load ~95 on 20
# cores and past 10 s inside the whole parallel suite at load ~110.
RELOAD_SWAP_BOUND_S = 60.0
# How long a served MCP call may wait for its answer: a call can drive a reload (its answer
# comes after the rebuild and the swap) or wait for one. Set as the client session's own read
# timeout, so a late answer fails the call with the SDK's named timeout error.
MCP_CALL_TIMEOUT_S = RELOAD_SWAP_BOUND_S + REQUEST_TIMEOUT_S


def _identity(raw_key: str, key_id: str, owner_id: str) -> tuple[str, dict[str, str]]:
    identity_key = redis_identity_settings().record_key(hash_api_key(raw_key))
    return identity_key, {"user_id": key_id, "description": "d", "owner_user_id": owner_id}


@dataclass
class AccessControl:
    """The in-memory identity and policy stores behind the real verifier."""

    redis: FakeRedis
    pg: FakeAccessControlPg


def install_access_control(monkeypatch: pytest.MonkeyPatch) -> AccessControl:
    """Provision an administrator key and a viewer key over in-memory identity and policy stores.

    The admin's key and owner carry the universal scope with no condition; the viewer's owner
    carries the seeded viewer condition. No route row is stored. Access control is on.
    """
    set_access_control(monkeypatch, enable=True)
    fake = FakeRedis(
        hashes=dict([_identity(ADMIN_KEY, "ad-key", "ad-owner"), _identity(VIEWER_KEY, "vw-key", "vw-owner")])
    )
    pg = FakeAccessControlPg()
    pg.add_policy("ad-key", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "ad-owner"})
    pg.add_policy("ad-owner", scopes=["*"])
    pg.add_policy("vw-key", scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "vw-owner"})
    pg.add_policy("vw-owner", scopes=["*"], condition={"content": VIEWER_JQ})
    install_access_control_stores(monkeypatch, pg, fake)
    return AccessControl(redis=fake, pg=pg)


# The SDK answers a streamable-HTTP POST, and opens a session's GET stream, with an SSE response
# whose reader stream the response iterates to its end and never closes; anyio reports that
# reader as unclosed when it is freed. A third-party resource report, matched narrowly.
IGNORE_UNCLOSED_SSE_READER = pytest.mark.filterwarnings("ignore:Unclosed <MemoryObjectReceiveStream:ResourceWarning")


@pytest.fixture
def served_process(monkeypatch: pytest.MonkeyPatch, process_env_restored: None, route_registry_restored: None) -> None:
    """The process a served app boots in: the access-control gate ON over in-memory stores and no
    stored env; the env and the route records the boot leaves are restored after the test."""
    install_access_control(monkeypatch)
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)


def studio_bundle(root: Path) -> Path:
    """Write a minimal built Studio bundle (the shell and the vendor modules) and return its path."""
    dist = root / "studio-dist"
    (dist / "vendor").mkdir(parents=True)
    for rel in studio_registry.VENDOR_MODULES.values():
        (dist / rel).write_text("export {};\n", encoding="utf-8")
    (dist / "index.html").write_text("<head><!--tai-importmap--></head><body>studio shell</body>", encoding="utf-8")
    return dist


def manifest(default_routers: str) -> dict[str, Any]:
    """The served manifest: one tool, the given router set."""
    return {"default_routers": default_routers, "tools": [TOOL_MANIFEST_ENTRY]}


@dataclass
class Served:
    """A running server: the base URL a client dials (the host prefix included), the server and its serving task."""

    base_url: str
    origin: str
    server: uvicorn.Server
    serving: asyncio.Task[None]


@asynccontextmanager
async def served(
    monkeypatch: pytest.MonkeyPatch,
    manifest_body: dict[str, Any],
    *,
    transport: asgi.Transport = "http",
    stateless_http: bool = False,
    prefix: str = "",
    timeout_graceful_shutdown: int = 1,
) -> AsyncIterator[Served]:
    """Serve ``create_app`` for ``manifest_body`` on a loopback port and yield its base URL.

    With ``prefix`` the app is mounted in a host application under that path, the host
    running the platform's lifespan, as the embed documents it. ``timeout_graceful_shutdown``
    is uvicorn's cap on the graceful stop.
    """
    boot_manifest = Manifest.model_validate(manifest_body)
    # A fresh sub-MCP router per served app: the process router caches sub-apps whose
    # lifespans run on the loop that built them, which ends with the test.
    monkeypatch.setattr(app, "_mcp_sub_app_router", SubMcpAppRouter(app=app))
    # ``sse_starlette`` ends every SSE response once it has seen a uvicorn server exit, through
    # a process-wide flag it never clears; each served app starts with it cleared.
    monkeypatch.setattr(AppStatus, "should_exit", False)

    async def read_boot_manifest() -> Manifest:
        return boot_manifest

    monkeypatch.setattr(app.lifecycle, "read_boot_manifest", read_boot_manifest)
    monkeypatch.setattr(app.config.config_manager, "read_manifest", lambda: manifest_body)
    platform = asgi.create_app(transport=transport, stateless_http=stateless_http)
    if prefix:

        @asynccontextmanager
        async def host_lifespan(_host: Starlette) -> AsyncIterator[None]:
            async with asgi.lifespan(platform):
                yield

        served_app: Any = Starlette(routes=[Mount(prefix, app=platform)], lifespan=host_lifespan)
    else:
        served_app = platform
    config = uvicorn.Config(
        served_app,
        host="127.0.0.1",
        port=0,
        lifespan="on",
        log_level="warning",
        timeout_graceful_shutdown=timeout_graceful_shutdown,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not server.started:
                if task.done():
                    task.result()
                    raise RuntimeError("the served app stopped before it started")
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        yield Served(base_url=f"{origin}{prefix}", origin=origin, server=server, serving=task)
    finally:
        server.should_exit = True
        await task
        gc.collect()


@dataclass
class ResponseLog:
    """Every response a client saw in a session, redirects included, as ``(method, path, status, content-type)``."""

    entries: list[tuple[str, str, int, str]] = field(default_factory=list)

    async def record(self, response: httpx.Response) -> None:
        self.entries.append(
            (
                response.request.method,
                response.request.url.path,
                response.status_code,
                response.headers.get("content-type", ""),
            )
        )

    def redirects(self) -> list[tuple[str, str, int, str]]:
        return [entry for entry in self.entries if 300 <= entry[2] < 400]

    def get_streams(self) -> list[tuple[str, str, int, str]]:
        return [entry for entry in self.entries if entry[0] == "GET"]


def logging_client_factory(log: ResponseLog) -> Callable[..., httpx.AsyncClient]:
    """The SDK's own HTTP-client factory with a hook recording every response it receives."""

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
        client.event_hooks["response"].append(log.record)
        return client

    return factory


def bearer(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


async def streamable_session_tools(url: str, headers: dict[str, str], log: ResponseLog) -> list[str]:
    """Open a streamable-HTTP session at ``url``, list its tools, and wait for the GET stream's answer."""
    client = logging_client_factory(log)(headers=headers, timeout=httpx.Timeout(REQUEST_TIMEOUT_S))
    async with (
        asyncio.timeout(REQUEST_TIMEOUT_S),
        client,
        streamable_http_client(url, http_client=client) as (read, write, session_id),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        listed = await session.list_tools()
        # A stateful session's SDK client opens its GET stream only after ``initialized`` and
        # treats a refusal as non-fatal, so wait until the GET's answer has been seen. A
        # stateless endpoint issues no session and the client opens no stream.
        while session_id() is not None and not log.get_streams():
            await asyncio.sleep(0.01)
        return [tool.name for tool in listed.tools]


async def sse_session_tools(url: str, headers: dict[str, str], log: ResponseLog) -> list[str]:
    """Open an SSE session at ``url`` and list its tools."""
    async with asyncio.timeout(REQUEST_TIMEOUT_S):
        async with (
            sse_client(
                url, headers=headers, timeout=REQUEST_TIMEOUT_S, httpx_client_factory=logging_client_factory(log)
            ) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            return [tool.name for tool in listed.tools]


@asynccontextmanager
async def mcp_session(url: str, *, call_timeout: float = MCP_CALL_TIMEOUT_S) -> AsyncIterator[ClientSession]:
    """An initialised SDK client session at ``url`` whose server-to-client stream the server has opened.

    ``call_timeout`` is the session's read timeout: a call unanswered by then fails with the
    SDK's named timeout error. A streamable-HTTP POST's HTTP read bound stays above it.
    """
    log = ResponseLog()
    factory = logging_client_factory(log)
    read_timeout = timedelta(seconds=call_timeout)
    if url.endswith("/sse"):
        async with (
            sse_client(url, headers=bearer(ADMIN_KEY), timeout=REQUEST_TIMEOUT_S, httpx_client_factory=factory) as (
                read,
                write,
            ),
            ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
        ):
            await session.initialize()
            await session.list_tools()
            yield session
        return
    # The HTTP read bound stays above the session's: the SDK's streamable-HTTP client ends a
    # POST whose HTTP read times out without telling the caller, so that call would wait unbounded.
    client = factory(
        headers=bearer(ADMIN_KEY), timeout=httpx.Timeout(REQUEST_TIMEOUT_S, read=call_timeout + REQUEST_TIMEOUT_S)
    )
    async with (
        client,
        streamable_http_client(url, http_client=client) as (read, write, _session_id),
        ClientSession(read, write, read_timeout_seconds=read_timeout) as session,
    ):
        await session.initialize()
        await session.list_tools()
        # The SDK client opens its standalone GET stream after ``initialized``; wait until
        # the server has answered it (the stream is then admitted and open).
        async with asyncio.timeout(REQUEST_TIMEOUT_S):
            while not log.get_streams():
                await asyncio.sleep(0.01)
        yield session


async def raw_request(
    origin: str, method: str, target: str, *, body: bytes = b"", headers: dict[str, str] | None = None
):
    """Send one HTTP/1.1 request with ``target`` on the wire exactly as given (no client-side path normalisation).

    Returns ``(status, headers, body)``.
    """
    host_port = origin.removeprefix("http://")
    host, port = host_port.split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    lines = [f"{method} {target} HTTP/1.1", f"Host: {host_port}", "Connection: close", f"Content-Length: {len(body)}"]
    lines.extend(f"{name}: {value}" for name, value in (headers or {}).items())
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body)
    await writer.drain()
    async with asyncio.timeout(REQUEST_TIMEOUT_S):
        raw = await reader.read()
    writer.close()
    head, _, payload = raw.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    status = int(status_line.split(" ")[1])
    parsed = {}
    for line in header_lines:
        name, _, value = line.partition(":")
        parsed[name.strip().lower()] = value.strip()
    return status, parsed, payload


INITIALIZE_BODY = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
).encode()

MCP_POST_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
