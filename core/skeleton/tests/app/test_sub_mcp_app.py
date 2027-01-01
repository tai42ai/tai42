"""``SubMcpAppRouter`` coverage: a mount's registration and what a serve makes of the stored one, the
build and the close of its sub-app, the mounts of each serving generation, and the ASGI ``__call__``
dispatch (slug parse, 404s, scope rewriting, and the auth-middleware gate).

The dispatch and lifecycle tests replace the sub-app build with a recording fake, so the router's
own logic is exercised without a real FastMCP server; what a mount serves of the live tools is read
from the server a real build makes. Auth is enforced app-level upstream (fastmcp wraps the whole app
including this mount), so an integration test pins the denial through the real
``ResourceGuardMiddleware`` wrapping a finalized, mounted app.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast, override

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from starlette.applications import Starlette
from tai42_contract.sub_mcp import RouteConfig
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, poll_until_blocking, wait_reached

from tai42_skeleton.app.boot_rules import SERVE_WORKERS_VAR
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.sub_mcp_app import (
    ROOT_PREFIX,
    SubMcpAppRouter,
    sub_mcp_access_pattern,
    sub_mcp_endpoint_url,
    sub_mcp_mount_url,
)
from tai42_skeleton.app.sub_mcp_lifespan import OpenSubApp, RunningCalls, SubAppLifespan
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.sub_mcp import store as store_mod
from tai42_skeleton.sub_mcp.store import InMemorySubMcpStore

from .._fakes.access_control_gate import set_access_control
from .._fakes.refused_entry import RefusedEntry

_NO_APP = cast("Starlette", None)


@pytest.fixture(autouse=True)
def store(monkeypatch: pytest.MonkeyPatch) -> InMemorySubMcpStore:
    """The registration store of this test alone."""
    fresh = InMemorySubMcpStore()
    monkeypatch.setattr(store_mod, "_IN_MEMORY_STORE", fresh)
    return fresh


class _Core:
    """A serving core stand-in: one generation's identity."""


class _FakeTools:
    """A live registry serving every name."""

    async def has_tool(self, _name: str) -> bool:
        return True


class _FakeApp:
    """A minimal owning-app stand-in: the generation the work belongs to, and the live one."""

    def __init__(self) -> None:
        self.tools = _FakeTools()
        self._live_serving_core = self._serving_core = _Core()


class _FakeLifespan(SubAppLifespan):
    """A ``SubAppLifespan`` whose close records the loop it ran on, then raises ``error`` when one is given."""

    def __init__(self, error: Exception | None = None) -> None:
        self._error_to_raise = error
        self.closed_on: asyncio.AbstractEventLoop | None = None

    async def aclose(self) -> None:
        self.closed_on = asyncio.get_running_loop()
        if self._error_to_raise is not None:
            raise self._error_to_raise


class _FakeSub:
    """A recording ASGI sub-server serving ``tools``; with ``gate`` set, a request answers once it opens."""

    def __init__(self, tools: list[str], error: Exception | None = None) -> None:
        self.tools = tools
        self.lifespan = _FakeLifespan(error)
        self.scopes: list[Any] = []
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()

    @property
    def closed(self) -> bool:
        return self.lifespan.closed_on is not None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.scopes.append(scope)
        self.entered.set()
        if self.gate is not None:
            await park_until(self.gate)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": "|".join(self.tools).encode()})


class _Builds:
    """The fake build of a router: every sub-app it made, and a gate a build parks on when set."""

    def __init__(self) -> None:
        self.made: list[_FakeSub] = []
        self.gate: asyncio.Event | None = None
        self.parked = asyncio.Event()
        self.close_error: Exception | None = None

    async def build(self, config: RouteConfig) -> OpenSubApp:
        sub = _FakeSub(config.tools, self.close_error)
        self.made.append(sub)
        if self.gate is not None:
            self.parked.set()
            await park_until(self.gate)
        return OpenSubApp(sub, sub.lifespan, RunningCalls())


class _FakeBuildRouter(SubMcpAppRouter):
    """A router whose sub-apps ``builds`` makes."""

    def __init__(self, builds: _Builds) -> None:
        super().__init__(app=cast("Any", _FakeApp()))
        self._builds = builds

    @override
    async def _build_sub_app(self, slug: str, config: RouteConfig) -> OpenSubApp:
        return await self._builds.build(config)


def _router() -> tuple[SubMcpAppRouter, _Builds]:
    builds = _Builds()
    return _FakeBuildRouter(builds), builds


def _mounted_scope(path: str, *, host_prefix: str = "", method: str = "POST") -> dict[str, Any]:
    """The scope a real Starlette mount of the router hands it: the full path, raw target
    included, and a ``root_path`` carrying every mount up to and including the router's own."""
    full = f"{host_prefix}{path}"
    return {
        "type": "http",
        "method": method,
        "path": full,
        "raw_path": full.encode(),
        "root_path": f"{host_prefix}{ROOT_PREFIX}",
    }


async def _drive(asgi: Any, scope: dict[str, Any]) -> list[Any]:
    sent: list[Any] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        sent.append(message)

    await asgi(scope, receive, send)
    return sent


async def _served_by(router: SubMcpAppRouter, slug: str = "svc") -> tuple[int, bytes]:
    """The status and body a request to ``slug`` answers: a fake sub-app's body is its tools."""
    start, body = await _drive(router, _mounted_scope(f"/app/{slug}/x"))
    return start["status"], body["body"]


NOT_FOUND = (404, b"Unknown Route")


# -- a registration -----------------------------------------------------------


def test_mount_url_and_access_pattern_are_served_per_slug():
    # The mount URL is the route-table key of the mount; the access pattern maps every
    # sub-path of exactly that mount, the slug escaped as a literal.
    assert sub_mcp_mount_url("chat-line") == "/app/chat-line"
    pattern = re.compile(sub_mcp_access_pattern("chat-line"))
    assert pattern.fullmatch("/app/chat-line/mcp")
    assert pattern.fullmatch("/app/chat-line/") is not None
    assert pattern.fullmatch("/app/chat-line") is None
    assert pattern.fullmatch("/app/chat-linex/mcp") is None


@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_the_endpoint_url_is_where_the_mount_answers_a_client(transport: str) -> None:
    async with _live_router() as router:
        await router.register_sub_mcp_app("svc", ["greet"], transport=transport)
        built = await router._get_or_build_app("svc")
        assert built is not None
        stream_path = cast("Starlette", built.asgi_app).state.path
    assert sub_mcp_endpoint_url("svc", transport) == f"{sub_mcp_mount_url('svc')}{stream_path}".rstrip("/")


async def test_root_prefix_and_routes_properties():
    router, _ = _router()
    assert router.root_prefix == ROOT_PREFIX
    assert router.routes == {}
    await router.bind_route("svc", ["t1"], transport="http")
    assert router.routes == {"svc": RouteConfig(tools=["t1"], transport="http")}


_TOOLS_MANIFEST = {"tools": [{"title": "fx", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}


@asynccontextmanager
async def _live_router() -> AsyncIterator[SubMcpAppRouter]:
    """The process app's router, the app serving ``greet``."""
    async with app.app_context(Manifest.model_validate(_TOOLS_MANIFEST)):
        router = cast("SubMcpAppRouter", app.sub_app.mcp_sub_app_router)
        async with router.lifespan(_NO_APP):
            yield router


async def test_router_register_refuses_unknown_tool():
    from tai42_skeleton.operations.errors import BadRequestError

    async with _live_router() as router:
        with pytest.raises(BadRequestError) as refused:
            await router.register_sub_mcp_app("ops", ["greet", "ghost", "phantom"])
        assert refused.value.message == (
            "served tool 'ghost' is not a registered tool\nserved tool 'phantom' is not a registered tool"
        )
        assert "ops" not in router.routes

        await router.register_sub_mcp_app("ops", ["greet"])
        assert router.routes["ops"] == RouteConfig(tools=["greet"], transport="http")


async def test_bind_route_binds_a_tool_no_registry_serves():
    router, _ = _router()
    await router.bind_route("ops", ["ghost"])
    assert router.routes["ops"] == RouteConfig(tools=["ghost"], transport="http")


@pytest.mark.parametrize("bad", ["bad/slug", "Bad", "svc\n", "-lead", "", "café"])
async def test_register_rejects_malformed_slug(bad: str):
    router, _ = _router()
    with pytest.raises(ValueError, match="must match"):
        await router.register_sub_mcp_app(bad, ["t1"])
    assert router.routes == {}


@pytest.mark.parametrize("bad", ["ws", "grpc", "HTTP", "", "stdio"])
async def test_register_refuses_a_transport_that_serves_nothing_over_http(bad: str):
    router, _ = _router()
    with pytest.raises(ValueError, match=re.escape("must be one of ('http', 'sse')")):
        await router.register_sub_mcp_app("svc", ["t1"], transport=bad)
    assert router.routes == {}


@pytest.mark.parametrize("bind", ["register_sub_mcp_app", "bind_route"])
async def test_an_sse_mount_is_refused_on_a_server_with_several_workers(monkeypatch: pytest.MonkeyPatch, bind: str):
    router, _ = _router()
    monkeypatch.setenv(SERVE_WORKERS_VAR, "2")
    with pytest.raises(ValueError, match="'svc' is not supported on a server with 2 workers: each SSE session"):
        await getattr(router, bind)("svc", [], transport="sse")
    assert router.routes == {}
    await getattr(router, bind)("svc", [], transport="http")

    monkeypatch.setenv(SERVE_WORKERS_VAR, "1")
    await getattr(router, bind)("svc", [], transport="sse")
    assert router.routes["svc"].transport == "sse"


async def test_route_mutation_and_the_close_it_causes_run_from_another_loop(store: InMemorySubMcpStore):
    # A register or unregister an in-process backend job drives on its own loop changes the
    # mounts at once; the sub-app closes on the loop that serves it.
    router, builds = _router()
    await router.bind_route("a", [])
    await store.save_route("a", RouteConfig(tools=[]))
    assert await _served_by(router, "a") == (200, b"")

    raised: list[BaseException] = []

    def on_job_loop() -> None:
        async def ops() -> None:
            await router.bind_route("b", [])
            await router.unregister_sub_mcp_app("a")

        try:
            asyncio.run(ops())
        except BaseException as exc:
            raised.append(exc)

    thread = threading.Thread(target=on_job_loop)
    thread.start()
    await poll_until(lambda: not thread.is_alive())

    assert raised == []
    assert list(router.routes) == ["b"]
    await poll_until(lambda: builds.made[0].closed)
    assert builds.made[0].lifespan.closed_on is asyncio.get_running_loop()


# -- what a serve makes of the stored registration ----------------------------


async def test_a_registration_changed_in_the_store_is_served_with_its_new_tools(store: InMemorySubMcpStore):
    # Another worker's edit reaches this one through the store alone.
    router, builds = _router()
    await store.save_route("svc", RouteConfig(tools=["old"]))
    assert await _served_by(router) == (200, b"old")

    await store.save_route("svc", RouteConfig(tools=["new"]))
    assert await _served_by(router) == (200, b"new")
    assert router.routes["svc"].tools == ["new"]
    await poll_until(lambda: builds.made[0].closed)
    assert not builds.made[1].closed


async def test_a_registration_deleted_from_the_store_is_served_no_more(store: InMemorySubMcpStore):
    router, builds = _router()
    await router.bind_route("svc", ["t"])
    await store.save_route("svc", RouteConfig(tools=["t"]))
    assert await _served_by(router) == (200, b"t")

    await store.delete_route("svc")
    assert await _served_by(router) == NOT_FOUND
    assert router.routes == {}
    await poll_until(lambda: builds.made[0].closed)


async def test_a_registration_made_at_the_router_is_served_with_nothing_stored(store: InMemorySubMcpStore):
    router, builds = _router()
    await router.register_sub_mcp_app("svc", [])
    assert await _served_by(router) == (200, b"")
    assert await _served_by(router) == (200, b"")
    assert len(builds.made) == 1
    assert await store.list_routes() == {}


async def test_an_unchanged_registration_keeps_its_built_app(store: InMemorySubMcpStore):
    router, builds = _router()
    await store.save_route("svc", RouteConfig(tools=["t"]))
    await _served_by(router)
    await router.bind_route("svc", ["t"])
    await _served_by(router)
    assert len(builds.made) == 1
    assert not builds.made[0].closed


@pytest.mark.parametrize(("change", "served"), [("replace", (200, b"new")), ("delete", NOT_FOUND)])
async def test_a_registration_changed_during_its_first_build_is_never_served_as_it_was(
    store: InMemorySubMcpStore, change: str, served: tuple[int, bytes]
):
    router, builds = _router()
    builds.gate = asyncio.Event()
    await store.save_route("svc", RouteConfig(tools=["old"]))
    first = asyncio.create_task(_served_by(router))
    await wait_reached(builds.parked, "the first build parked")

    if change == "replace":
        await store.save_route("svc", RouteConfig(tools=["new"]))
        await router.bind_route("svc", ["new"])
    else:
        await store.delete_route("svc")
        await router.unregister_sub_mcp_app("svc")
    builds.gate.set()

    assert await first == served
    assert await _served_by(router) == served
    await poll_until(lambda: builds.made[0].closed)


async def test_a_delete_during_the_first_requests_store_read_holds_from_the_next_request(
    monkeypatch: pytest.MonkeyPatch, store: InMemorySubMcpStore
):
    router, _ = _router()
    await store.save_route("svc", RouteConfig(tools=["old"]))
    read, resume = asyncio.Event(), asyncio.Event()
    get_route = store.get_route

    async def slow_get_route(slug: str) -> RouteConfig | None:
        stored = await get_route(slug)
        read.set()
        await park_until(resume)
        return stored

    monkeypatch.setattr(store, "get_route", slow_get_route)
    first = asyncio.create_task(_served_by(router))
    await wait_reached(read, "the first request's store read")
    await store.delete_route("svc")
    await router.unregister_sub_mcp_app("svc")
    resume.set()
    await first
    assert await _served_by(router) == NOT_FOUND


async def test_first_requests_arriving_together_are_served_by_one_app(
    monkeypatch: pytest.MonkeyPatch, store: InMemorySubMcpStore
):
    # The second request reads the store before the first bound the mount, and goes on only
    # once the first one's call runs on the built app.
    router, builds = _router()
    await store.save_route("svc", RouteConfig(tools=["t"]))
    resumes = [asyncio.Event(), asyncio.Event()]
    reads: list[None] = []
    get_route = store.get_route

    async def staggered_get_route(slug: str) -> RouteConfig | None:
        stored = await get_route(slug)
        reads.append(None)
        await park_until(resumes[len(reads) - 1])
        return stored

    monkeypatch.setattr(store, "get_route", staggered_get_route)
    first = asyncio.create_task(_served_by(router))
    second = asyncio.create_task(_served_by(router))
    await poll_until(lambda: len(reads) == 2)
    resumes[0].set()
    await poll_until(lambda: len(builds.made) == 1)
    resumes[1].set()

    assert await asyncio.gather(first, second) == [(200, b"t"), (200, b"t")]
    assert len(builds.made) == 1
    assert not builds.made[0].closed


async def test_requests_waiting_on_one_build_share_it(store: InMemorySubMcpStore):
    router, builds = _router()
    builds.gate = asyncio.Event()
    await store.save_route("svc", RouteConfig(tools=["t"]))
    requests = [asyncio.create_task(_served_by(router)) for _ in range(3)]
    await wait_reached(builds.parked, "the first build parked")
    builds.gate.set()
    assert await asyncio.gather(*requests) == [(200, b"t")] * 3
    assert len(builds.made) == 1


# -- the close of a replaced or removed app -----------------------------------


@pytest.mark.parametrize("change", ["replace", "remove"])
async def test_a_running_call_answers_before_its_app_closes(store: InMemorySubMcpStore, change: str):
    router, builds = _router()
    await store.save_route("svc", RouteConfig(tools=["old"]))
    await _served_by(router)
    [old] = builds.made
    old.gate = asyncio.Event()
    old.entered.clear()
    running = asyncio.create_task(_served_by(router))
    await wait_reached(old.entered, "the call running on the mount")

    if change == "replace":
        await store.save_route("svc", RouteConfig(tools=["new"]))
        await router.bind_route("svc", ["new"])
        assert await _served_by(router) == (200, b"new")
    else:
        await store.delete_route("svc")
        await router.unregister_sub_mcp_app("svc")
        assert await _served_by(router) == NOT_FOUND
    assert not old.closed, "the app closed under its running call"

    old.gate.set()
    assert await running == (200, b"old")
    await poll_until(lambda: old.closed)


async def test_an_open_server_to_client_stream_holds_no_close(store: InMemorySubMcpStore):
    router, builds = _router()
    await store.save_route("svc", RouteConfig(tools=["t"]))
    await _served_by(router)
    [sub] = builds.made
    sub.gate = asyncio.Event()
    sub.entered.clear()
    stream = asyncio.create_task(_drive(router, _mounted_scope("/app/svc/x", method="GET")))
    await wait_reached(sub.entered, "the stream open on the mount")

    await store.delete_route("svc")
    await router.unregister_sub_mcp_app("svc")
    await poll_until(lambda: sub.closed)
    sub.gate.set()
    await stream


async def test_a_failed_close_is_logged_with_the_mount_gone(
    store: InMemorySubMcpStore, caplog: pytest.LogCaptureFixture
):
    router, builds = _router()
    builds.close_error = RuntimeError("teardown boom")
    await store.save_route("svc", RouteConfig(tools=["t"]))
    await _served_by(router)
    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.app.sub_mcp_app"):
        await store.delete_route("svc")
        await router.unregister_sub_mcp_app("svc")
        assert router.routes == {}
        await poll_until(lambda: "Error shutting down MCP app svc" in caplog.text)
    assert "teardown boom" in caplog.text


def test_a_change_never_waits_for_the_loop_that_serves_the_app(store: InMemorySubMcpStore):
    # The serving loop is held while another thread drops the mounts: the drop returns, and the
    # app closes on the serving loop once that loop runs again.
    router, builds = _router()
    serving = asyncio.new_event_loop()
    thread = threading.Thread(target=serving.run_forever, daemon=True)
    thread.start()
    asyncio.run_coroutine_threadsafe(store.save_route("svc", RouteConfig(tools=["t"])), serving).result(WAIT_TIMEOUT_S)
    asyncio.run_coroutine_threadsafe(_served_by(router), serving).result(WAIT_TIMEOUT_S)

    held, release = threading.Event(), threading.Event()

    def _hold() -> None:
        held.set()
        release.wait(WAIT_TIMEOUT_S)

    serving.call_soon_threadsafe(_hold)
    poll_until_blocking(held.is_set)
    router.reset()
    assert router.routes == {}
    assert not builds.made[0].closed
    release.set()
    poll_until_blocking(lambda: builds.made[0].closed)
    assert builds.made[0].lifespan.closed_on is serving

    serving.call_soon_threadsafe(serving.stop)
    poll_until_blocking(lambda: not thread.is_alive())
    serving.close()


# -- the mounts of each serving generation ------------------------------------


async def test_a_builds_registrations_are_served_once_its_generation_is_live(store: InMemorySubMcpStore):
    router, builds = _router()
    owner = cast("_FakeApp", router._app)
    live = owner._live_serving_core
    await router.register_sub_mcp_app("live", [])
    assert await _served_by(router, "live") == (200, b"")

    owner._serving_core = built = _Core()
    router.reset()
    await router.register_sub_mcp_app("built", [])
    assert list(router.routes) == ["built"]
    assert await _served_by(router, "live") == (200, b"")
    assert await _served_by(router, "built") == NOT_FOUND
    assert not builds.made[0].closed, "the build closed a mount of the live generation"

    # A refused build: its core is dropped, the live generation's mounts stand.
    owner._serving_core = live
    assert list(router.routes) == ["live"]

    owner._serving_core = owner._live_serving_core = built
    assert await _served_by(router, "built") == (200, b"")
    assert await _served_by(router, "live") == NOT_FOUND


async def test_a_generations_lifespan_closes_its_own_apps_alone(store: InMemorySubMcpStore):
    router, builds = _router()
    owner = cast("_FakeApp", router._app)
    old_generation = router.lifespan(_NO_APP)
    await old_generation.__aenter__()
    await router.register_sub_mcp_app("svc", [])
    await _served_by(router)

    owner._serving_core = owner._live_serving_core = _Core()
    async with router.lifespan(_NO_APP):
        await router.register_sub_mcp_app("svc", [])
        await _served_by(router)
        old, new = builds.made
        await old_generation.__aexit__(None, None, None)
        assert (old.closed, new.closed) == (True, False)
        assert await _served_by(router) == (200, b"")
    assert new.closed


async def test_a_generations_end_closes_a_dropped_app_whose_call_still_runs(store: InMemorySubMcpStore):
    router, builds = _router()
    async with router.lifespan(_NO_APP):
        await router.register_sub_mcp_app("svc", [])
        await _served_by(router)
        [sub] = builds.made
        sub.gate = asyncio.Event()
        sub.entered.clear()
        running = asyncio.create_task(_served_by(router))
        await wait_reached(sub.entered, "the call running on the mount")
        await router.unregister_sub_mcp_app("svc")
        assert not sub.closed
    assert sub.closed
    sub.gate.set()
    await running


async def test_every_app_of_an_ending_generation_is_closed_and_the_failures_raised():
    router, builds = _router()
    builds.close_error = RuntimeError("teardown boom")
    generation = router.lifespan(_NO_APP)
    await generation.__aenter__()
    for slug in ("a", "b"):
        await router.register_sub_mcp_app(slug, [])
        await _served_by(router, slug)
    with pytest.raises(ExceptionGroup, match="sub-MCP app shutdown failures") as failed:
        await generation.__aexit__(None, None, None)
    assert len(failed.value.exceptions) == 2
    assert [sub.closed for sub in builds.made] == [True, True]


# -- ASGI dispatch ------------------------------------------------------------


async def test_websocket_scope_is_closed_explicitly():
    router, _ = _router()
    # A websocket routed under the mount is closed with policy code 1008 (a log
    # line accompanies it), never left hanging with no ASGI message.
    sent = await _drive(router, {"type": "websocket", "path": "/app/svc"})
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_lifespan_scope_is_ignored():
    router, _ = _router()
    assert await _drive(router, {"type": "lifespan"}) == []


async def test_missing_slug_is_404():
    router, _ = _router()
    sent = await _drive(router, _mounted_scope("/app/"))
    assert (sent[0]["status"], sent[1]["body"]) == (404, b"Missing Slug")


async def test_unknown_route_is_404():
    router, _ = _router()
    assert await _served_by(router, "ghost") == NOT_FOUND


@pytest.mark.parametrize("host_prefix", ["", "/host"], ids=["direct", "host-prefix"])
@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_dispatch_hands_the_sub_app_the_path_relative_to_its_slug_mount(transport: str, host_prefix: str):
    router, builds = _router()
    await router.register_sub_mcp_app("svc", [], transport=transport)
    # The slug is read from the path relative to the router's own mount, whatever host
    # prefix the request arrived under; the sub-app is mounted at "<root_path>/<slug>"
    # and serves the remainder, so an SSE sub-app announces a message address carrying
    # every prefix.
    sent = await _drive(router, _mounted_scope("/app/svc/foo", host_prefix=host_prefix))
    assert sent[0]["status"] == 200
    [scope] = builds.made[0].scopes
    assert (scope["path"], scope["root_path"]) == ("/foo", f"{host_prefix}/app/svc")


@pytest.mark.parametrize("path", ["/app/svc", "/app/svc/"])
async def test_dispatch_serves_the_slug_mount_itself_as_the_sub_app_root(path: str):
    router, builds = _router()
    await router.register_sub_mcp_app("svc", [])
    await _drive(router, _mounted_scope(path))
    [scope] = builds.made[0].scopes
    assert (scope["path"], scope["root_path"]) == ("/", "/app/svc")


@pytest.mark.parametrize(
    "path",
    ["/app//svc", "/app//svc/../../../api/login/claim", "/app/svc/./x", "/app/%73vc", "/app/svc/x/.."],
)
async def test_dispatch_answers_a_non_canonical_path_404_without_looking_up_the_slug(path: str):
    router, builds = _router()
    await router.register_sub_mcp_app("svc", [])
    sent = await _drive(router, _mounted_scope(path))
    assert (sent[0]["status"], sent[1]["body"]) == NOT_FOUND
    assert builds.made == []


async def test_unauthenticated_request_is_denied_by_the_real_resource_guard():
    # fastmcp installs its auth chain APP-LEVEL, wrapping the whole app including
    # the /app mount, so an unauthenticated /app/<slug>/... request is denied
    # upstream before it reaches the router's dispatch — the router relies on the
    # app-level chain that guards the mount. Drive the REAL
    # ``ResourceGuardMiddleware`` (not a hand-built stub): mount the router the way
    # ``HttpSurface.finalize`` does, wrap the genuine guard around the whole mount,
    # and assert the denial runs through the real auth chain, plus that an
    # authenticated request reaches the sub-server (the mount is live).
    from starlette.authentication import AuthCredentials
    from starlette.testclient import TestClient

    from tai42_skeleton.access_control.middleware import ResourceGuardMiddleware

    router, _ = _router()
    await router.register_sub_mcp_app("svc", [])

    class _FakeVerifier:
        # Every /app route resolves to a protected resource, so the guard's auth
        # decision (not route config) governs the denial.
        async def resolve_resource_ids(self, path, method=None, *, policy_version=None):
            return ["protected-res"]

    class _Authenticate:
        # Stand in for the upstream access decision middleware: populate an
        # authenticated user + wildcard scopes ONLY when a credential is present, so
        # the real ResourceGuardMiddleware below makes the genuine allow/deny call.
        def __init__(self, app):
            self._app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization"):
                scope["user"] = SimpleNamespace(
                    is_authenticated=True,
                    is_admin=True,
                    token=SimpleNamespace(client_id="tester", scopes=["*"], claims={}),
                )
                scope["auth"] = AuthCredentials(["*"])
            await self._app(scope, receive, send)

    # Mount the router the way HttpSurface.finalize does, then wrap the app-level
    # auth chain (identity shim → real resource guard) around the whole mount.
    inner = Starlette()
    inner.mount(ROOT_PREFIX, router)
    guarded = ResourceGuardMiddleware(inner, verifier=cast("Any", _FakeVerifier()), public_resource_id="public-res")
    client = TestClient(_Authenticate(guarded))

    # No credential: the real ResourceGuardMiddleware denies (401) before the
    # request ever reaches the router's dispatch.
    assert client.get("/app/svc/foo").status_code == 401
    # With a credential: identity resolves, the guard authorizes, the mount serves.
    assert client.get("/app/svc/foo", headers={"Authorization": "Bearer t"}).status_code == 200


# -- the real build -----------------------------------------------------------


async def _tools_of(server: FastMCP) -> dict[str, str | None]:
    """The tools a client of ``server`` is listed, each with its description."""
    async with Client(server) as client:
        return {tool.name: tool.description for tool in await client.list_tools()}


async def test_a_mount_lists_and_calls_the_live_tool(
    monkeypatch: pytest.MonkeyPatch, built_sub_mcp_servers: list[FastMCP]
):
    set_access_control(monkeypatch, enable=False)
    async with _live_router() as router:
        await router.register_sub_mcp_app("svc", ["greet"])
        await router._get_or_build_app("svc")
        [mount] = built_sub_mcp_servers
        assert list(await _tools_of(mount)) == ["greet"]

        def greet(first: str, last: str) -> str:
            """The new form."""
            return f"{first} {last}"

        app.tools.remove_tool("greet")
        app.tools.tool(greet, force=True)
        assert await _tools_of(mount) == {"greet": "The new form."}
        async with Client(mount) as client:
            result = await client.call_tool("greet", {"first": "a", "last": "b"})
        assert result.data == "a b"


async def test_a_mount_serves_its_live_tools_and_names_the_missing_ones(
    monkeypatch: pytest.MonkeyPatch,
    built_sub_mcp_servers: list[FastMCP],
    caplog: pytest.LogCaptureFixture,
    store: InMemorySubMcpStore,
):
    set_access_control(monkeypatch, enable=False)

    def farewell() -> str:
        """Served by the app, not named by the mount."""
        return "bye"

    async with _live_router() as router:
        app.tools.tool(farewell, force=True)
        await store.save_route("svc", RouteConfig(tools=["greet", "ghost"]))
        with caplog.at_level(logging.WARNING, logger="tai42_skeleton.app.sub_mcp_app"):
            await router._get_or_build_app("svc")
            await router._get_or_build_app("svc")
        [mount] = built_sub_mcp_servers
        assert [record.message for record in caplog.records if record.name == "tai42_skeleton.app.sub_mcp_app"] == [
            "sub-MCP app 'svc' serves no tool under ['ghost']: not a registered tool"
        ]
        assert list(await _tools_of(mount)) == ["greet"]
        async with Client(mount) as client:
            for unserved in ("ghost", "farewell"):
                with pytest.raises(ToolError, match=f"^unknown tool: {unserved}$"):
                    await client.call_tool(unserved, {})


async def test_sub_app_carries_the_body_size_cap_inside_its_own_error_handler():
    # Each sub-app is a full Starlette app with its OWN ServerErrorMiddleware, so the
    # base app's body-size cap (outside the mount) cannot convert an over-cap escape on
    # a sub-MCP route into a 413 — that inner error handler would commit a 500 first.
    from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware

    async with _live_router() as router:
        for transport in ("http", "sse"):
            slug = f"{transport}-svc"
            await router.register_sub_mcp_app(slug, ["greet"], transport=transport)
            built = await router._get_or_build_app(slug)
            assert built is not None
            assert await router._get_or_build_app(slug) is built
            assert any(m.cls is BodyLimitMiddleware for m in cast("Starlette", built.asgi_app).user_middleware)


async def test_build_propagates_a_lifespan_enter_failure(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        FastMCP, "_lifespan_manager", lambda _server: RefusedEntry(lambda: RuntimeError("lifespan boom"))
    )
    router = SubMcpAppRouter(app=cast("Any", _FakeApp()))
    await router.register_sub_mcp_app("svc", [])
    with pytest.raises(RuntimeError, match="lifespan boom"):
        await router._get_or_build_app("svc")
