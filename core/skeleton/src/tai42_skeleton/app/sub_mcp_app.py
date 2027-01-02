"""Per-worker routing and lifespan management for the mounted sub-MCP apps under ``/app/{slug}``."""

import asyncio
import logging
import re
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override
from weakref import WeakKeyDictionary

from fastmcp import FastMCP
from fastmcp.server.http import create_sse_app
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec
from starlette.applications import Starlette
from starlette.middleware import Middleware
from tai42_contract.doors import DoorDeclaration
from tai42_contract.plugins import PATH_SEGMENT_SLUG_RE
from tai42_contract.sub_mcp import RouteConfig
from tai42_contract.sub_mcp import SubMcpAppRouter as SubMcpAppRouterContract

from tai42_skeleton.access_control.path_canon import decoded_request_path, sent_path_is_canonical
from tai42_skeleton.app.boot_rules import serve_workers
from tai42_skeleton.app.epoch import boot_stateless_http
from tai42_skeleton.app.sub_mcp_lifespan import OpenSubApp, RunningCalls, RunningCallsMiddleware, SubAppLifespan
from tai42_skeleton.app.transport_stream import (
    SessionCallAdmissionMiddleware,
    TransportStreamDrainExemptMiddleware,
    bind_sse_session_ender,
    lift_sse_body_cap,
    lift_streamable_http_body_cap,
)
from tai42_skeleton.middleware.audit_log import AuditLogMiddleware
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.settings.audit_log import audit_log_settings
from tai42_skeleton.sub_mcp.store import get_sub_mcp_store
from tai42_skeleton.tools.binding.errors import UnknownToolError

if TYPE_CHECKING:
    from tai42_skeleton.app.server import ServingCore, TaiMCP

logger = logging.getLogger(__name__)

#: The door of a mounted sub-MCP app: its routes and its ``tools/call``.
SUB_MCP_DOOR = DoorDeclaration(
    name="sub-mcp",
    identity="caller",
    thread="one-shot",
    may_start=("tool-run", "model-call"),
    studio_page="servedEndpoints",
    owner=__name__,
)

ROOT_PREFIX = "/app"

# The inner path segments of an SSE sub-MCP app, relative to its ``/app/{slug}`` mount: the
# event stream and the message endpoint the stream announces.
SSE_STREAM_SEGMENT = "sse"
SSE_MESSAGES_SEGMENT = "messages"


def sub_mcp_mount_url(slug: str) -> str:
    """The served URL the sub-MCP app ``slug`` mounts at — its route-table key."""
    return f"{ROOT_PREFIX}/{slug}"


def sub_mcp_endpoint_url(slug: str, transport: str) -> str:
    """The URL an MCP client of the sub-MCP app ``slug`` connects to on ``transport``."""
    mount_url = sub_mcp_mount_url(slug)
    return f"{mount_url}/{SSE_STREAM_SEGMENT}" if transport == "sse" else mount_url


def sub_mcp_access_pattern(slug: str) -> str:
    """The dynamic route pattern mapping every sub-path of ``slug``'s mount to its mount URL."""
    return f"^{re.escape(sub_mcp_mount_url(slug))}/.*$"


# A slug is dispatched as ONE path segment, so it must be a single lowercase-safe
# segment (``PATH_SEGMENT_SLUG_RE``): a ``/`` (or a trailing newline) would mint a route
# that is unreachable and undeletable. Validated here at the core so EVERY caller — the
# registration operation AND the backup-restore path — is checked.

# The transports that serve over HTTP, so the only ones a mount can be reached on.
_VALID_TRANSPORTS = ("http", "sse")


def is_valid_slug(slug: str) -> bool:
    """Whether ``slug`` is a well-formed sub-MCP slug: one lowercase-safe path segment."""
    return PATH_SEGMENT_SLUG_RE.match(slug) is not None


def validate_registration(slug: str, transport: str) -> None:
    """Reject a malformed slug, or a transport this server cannot serve a mount on.

    The single validation the router core and the durable write service (which
    validates BEFORE its store write, so invalid input never persists) share. An SSE session
    lives in the worker that opened it, and its messages reach any worker, so ``sse`` is
    refused where the server runs more than one.
    """
    if not is_valid_slug(slug):
        raise ValueError(f"slug {slug!r} must match {PATH_SEGMENT_SLUG_RE.pattern} (one lowercase path segment)")
    if transport not in _VALID_TRANSPORTS:
        raise ValueError(
            f"transport {transport!r} of sub-MCP app {slug!r} must be one of {_VALID_TRANSPORTS}, "
            "the transports that serve over HTTP"
        )
    workers = serve_workers()
    if transport == "sse" and workers > 1:
        raise ValueError(
            f"transport 'sse' of sub-MCP app {slug!r} is not supported on a server with {workers} workers: "
            "each SSE session is pinned to the worker that created it. Use 'http', or run one worker"
        )


async def assert_served_tools_resolve(tools: Sequence[str]) -> None:
    """Refuse a registration naming a tool the live registry does not serve: one 400 line per such tool."""
    from tai42_skeleton.operations.reference_check import RegistryReference, assert_references_resolve

    await assert_references_resolve([RegistryReference("served tool", tool) for tool in tools])


async def _not_found(send: Callable[[dict[str, Any]], Awaitable[None]], body: bytes) -> None:
    await send({"type": "http.response.start", "status": 404, "headers": []})
    await send({"type": "http.response.body", "body": body})


class _LiveTools(Provider):
    """The tools of one mount: under each name it names, the tool the worker serves now."""

    def __init__(self, app: "TaiMCP", names: Sequence[str]) -> None:
        super().__init__()
        self._app = app
        self._names = tuple(dict.fromkeys(names))

    async def _list_tools(self) -> Sequence[Tool]:
        return [tool for name in self._names if (tool := await self._get_tool(name)) is not None]

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        if name not in self._names:
            return None
        try:
            tool = await self._app.tools.get_tool(name)
        except UnknownToolError:
            return None
        return tool if version is None or version.matches(tool.version) else None

    async def missing(self) -> list[str]:
        """The names the worker serves no tool under."""
        return [name for name in self._names if not await self._app.tools.has_tool(name)]


@dataclass(eq=False)
class _Mount:
    """One registration of a slug; a changed registration is another object."""

    config: RouteConfig
    # Whether the durable store holds this registration, so its absence there ends the mount.
    stored: bool
    app: OpenSubApp | None = None
    # Taken on the serving loop alone.
    building: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(eq=False)
class _Mounts:
    """The mounts of one serving generation, and every sub-app opened for it and not yet closed."""

    bound: dict[str, _Mount] = field(default_factory=dict)
    open_apps: set[OpenSubApp] = field(default_factory=set)


class SubMcpAppRouter(SubMcpAppRouterContract):
    """Per-worker router of the sub-MCP mounts, one set of them per serving generation.

    The store (``tai42_skeleton.sub_mcp.store``) is the source of truth for every
    ``slug -> RouteConfig`` binding a registration persisted. Every serve reads the slug's stored
    registration and compares it with the one bound here: a different one is bound and built
    anew, and one bound from the store that is stored no longer is dropped. A registration made
    at :meth:`register_sub_mcp_app` stores nothing and is served as bound.

    The mounts are kept per serving core. A registration made by an epoch build's own work goes
    to the core under construction, every other one to the live core, and a request is served
    from the live core's: what a build registers takes effect when its generation is swapped in,
    and a discarded build's goes with its core.

    Sub-MCP routing state is uvicorn-worker-scoped: only these HTTP/MCP workers serve
    ``/app/{slug}``; backend workers do not participate and the worker bus is not the
    propagation mechanism.
    """

    def __init__(self, app: "TaiMCP") -> None:
        """Bind the router to its owning ``app``, with no mounts."""
        self._app = app
        self._generations: WeakKeyDictionary[ServingCore, _Mounts] = WeakKeyDictionary()
        # A register or unregister may run on an in-process backend job's own loop while the
        # serving loop dispatches, so the guard is a threading lock, never held across an await.
        self._state_lock = threading.Lock()

    @property
    def root_prefix(self):
        """The path prefix every sub-MCP app mounts under."""
        return ROOT_PREFIX

    @property
    def routes(self) -> dict[str, RouteConfig]:
        """The ``slug -> RouteConfig`` bindings of the generation the calling work belongs to."""
        mounts = self._mounts_of(self._app._serving_core)
        with self._state_lock:
            return {slug: mount.config for slug, mount in mounts.bound.items()}

    def _mounts_of(self, core: "ServingCore") -> _Mounts:
        with self._state_lock:
            return self._generations.setdefault(core, _Mounts())

    async def register_sub_mcp_app(self, slug: str, tools: list[str], transport: str = "http"):
        """Register or replace the sub-MCP app for ``slug``, refusing a tool the live registry does not serve.

        The slug and transport are validated, then every served tool is resolved (a 400 naming each
        unserved one, nothing bound), then the route is bound. Nothing is stored.
        """
        validate_registration(slug, transport)
        await assert_served_tools_resolve(tools)
        config = RouteConfig(tools=tools, transport=transport)
        self._bind(self._mounts_of(self._app._serving_core), slug, config, stored=False)

    async def bind_route(self, slug: str, tools: list[str], transport: str = "http") -> None:
        """Bind or replace the route for ``slug`` from its stored registration; reads no registry."""
        config = RouteConfig(tools=tools, transport=transport)
        self._bind(self._mounts_of(self._app._serving_core), slug, config, stored=True)

    def _bind(self, mounts: _Mounts, slug: str, config: RouteConfig, *, stored: bool) -> None:
        """Bind ``slug`` to ``config``; the registration already bound keeps its app and its sessions."""
        validate_registration(slug, config.transport)
        with self._state_lock:
            held = mounts.bound.get(slug)
            if held is not None and held.config == config:
                held.stored = held.stored or stored
                return
            mounts.bound[slug] = _Mount(config=config, stored=stored)
        if held is not None:
            logger.info("Reloading MCP app: %s", slug)
            self._close_answered(mounts, slug, held.app)

    async def unregister_sub_mcp_app(self, slug: str):
        """Drop ``slug``; its live instance, if any, closes once its running calls have answered."""
        self._drop(self._mounts_of(self._app._serving_core), slug)

    def _drop(self, mounts: _Mounts, slug: str) -> None:
        with self._state_lock:
            held = mounts.bound.pop(slug, None)
        if held is not None:
            self._close_answered(mounts, slug, held.app)

    def reset(self) -> None:
        """Drop every mount of the generation the calling work belongs to, before it registers its own."""
        mounts = self._mounts_of(self._app._serving_core)
        for slug in self.routes:
            self._drop(mounts, slug)

    def _close_answered(self, mounts: _Mounts, slug: str, app: OpenSubApp | None) -> None:
        """Close ``app``, bound to nothing any more, in the background once its running calls have answered.

        The caller never waits for it: it may be one of those calls. A failed close is logged at
        ERROR; the mount is gone whatever the close did.
        """
        if app is None:
            return

        async def close() -> None:
            await app.calls.answered()
            try:
                await app.aclose()
            except Exception:
                logger.exception("Error shutting down MCP app %s", slug)
            finally:
                with self._state_lock:
                    mounts.open_apps.discard(app)

        app.run_on_its_loop(close())

    async def _build_sub_app(self, slug: str, config: RouteConfig) -> OpenSubApp:
        """Build the sub-app for ``slug`` from ``config`` and enter its lifespan; reads no router state.

        The lifespan is entered inside a dedicated task (see :class:`SubAppLifespan`) so its
        fastmcp ``_current_server`` ContextVar token is reset in the SAME context at teardown; on a
        lifespan-enter failure that task has already unwound it and ``start()`` re-raises.
        """
        tools = _LiveTools(self._app, config.tools)
        missing = await tools.missing()
        if missing:
            logger.warning("sub-MCP app %r serves no tool under %s: not a registered tool", slug, missing)
        mcp = FastMCP(f"{slug}-MCP", providers=[tools])
        mcp.provider_error_strategy = "raise"
        # A call of an SSE session on this mount is counted against the drain on its own,
        # outermost so every call is counted, refused or not (as on the main server).
        mcp.add_middleware(SessionCallAdmissionMiddleware())
        calls = RunningCalls()
        mcp.add_middleware(RunningCallsMiddleware(calls))

        # The sub-MCP ``tools/call`` adapter: each mount builds its OWN FastMCP, which the main
        # server's middleware never reaches, so every call through the mount goes through the
        # ``run_tool`` seam by this fastmcp ``on_call_tool`` middleware, never the Starlette
        # ``sub_middleware`` list below, where it would never fire.
        from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

        mcp.add_middleware(McpToolEdgeMiddleware(self._app, door=SUB_MCP_DOOR.name))

        # Each sub-app is a full Starlette app with its OWN ServerErrorMiddleware, so
        # the base app's body-size cap (outside the mount) cannot convert an over-cap
        # escape on a sub-MCP route into a 413 — that inner error handler would commit
        # a 500 first. Give every sub-app the cap inside its own stack, as the base app
        # does, so a streamed over-cap body on /app/{slug}/... answers 413 too.
        #
        # Audit the sub-app for ITSELF, gated on the SAME switch and positioned OUTSIDE
        # the body cap (audit wraps the cap, mirroring the base app's order), so a
        # sub-MCP request records its own inner route alongside the base app's
        # ``/app/<unmatched>`` line. The outer gate has already bound the caller id, so
        # this inner line names the resolved principal. Off means ABSENT here, never a
        # registered no-op.
        #
        # The sub-app's transport stream is exempt from the retire drain inside its own
        # stack too, matched on the stream path the sub-app serves; an SSE stream carries
        # its session's replies.
        def sub_middleware(stream_path: str, *, carries_replies: bool) -> list[Middleware]:
            return [
                *([Middleware(AuditLogMiddleware)] if audit_log_settings().enable else []),
                Middleware(BodyLimitMiddleware),
                Middleware(
                    TransportStreamDrainExemptMiddleware, stream_path=stream_path, carries_replies=carries_replies
                ),
            ]

        # The dispatcher hands every sub-app a scope relative to its ``/app/{slug}`` mount
        # (see ``__call__``), so the sub-app's routes are relative paths.
        if config.transport == "sse":
            # The message endpoint is mounted and announced in the form that ends in a slash:
            # the mount matches the announced address itself, so no message is redirected.
            # The transport composes the announced address from the scope's ``root_path``, so
            # it carries every prefix the stream request arrived under.
            sse_path = f"/{SSE_STREAM_SEGMENT}"
            message_path = f"/{SSE_MESSAGES_SEGMENT}/"
            sub_app = create_sse_app(
                mcp,
                message_path=message_path,
                sse_path=sse_path,
                middleware=sub_middleware(sse_path, carries_replies=True),
            )
            # The mount's sessions end with the lifespan that owns it (its generation's close).
            bind_sse_session_ender(sub_app, message_path)
            lift_sse_body_cap(sub_app, message_path)
        else:
            # The streamable-HTTP endpoint lives at the sub-app ROOT (an ``/app/{slug}``
            # request is dispatched as ``/``), and runs in the stateless mode the worker booted
            # with, so a multi-worker deployment serves it like the main endpoint.
            sub_app = mcp.http_app(
                path="/", middleware=sub_middleware("/", carries_replies=False), stateless_http=boot_stateless_http()
            )
            lift_streamable_http_body_cap(sub_app)

        app_lifespan = SubAppLifespan(sub_app)
        # start() enters the lifespan in its dedicated task and blocks until it is
        # live, re-raising (with the lifespan already unwound) on an enter failure, so
        # a raised build leaves nothing half-open for the caller to clean up.
        await app_lifespan.start()
        return OpenSubApp(sub_app, app_lifespan, calls)

    async def _get_or_build_app(self, slug: str) -> OpenSubApp | None:
        """The open sub-app of ``slug``'s registration as it is stored now, or ``None`` where none is bound.

        The build of one registration runs once, its other first requests waiting on it. One
        replaced or dropped while it was built is closed unserved, and the registration bound by
        then is served instead.
        """
        stored = await get_sub_mcp_store().get_route(slug)
        mounts = self._mounts_of(self._app._live_serving_core)
        self._follow_store(mounts, slug, stored)
        while (mount := mounts.bound.get(slug)) is not None:
            async with mount.building:
                if mounts.bound.get(slug) is not mount:
                    continue
                if mount.app is not None:
                    return mount.app
                app = await self._build_sub_app(slug, mount.config)
                with self._state_lock:
                    if mounts.bound.get(slug) is mount:
                        mount.app = app
                        mounts.open_apps.add(app)
                        return app
            self._close_answered(mounts, slug, app)
        return None

    def _follow_store(self, mounts: _Mounts, slug: str, stored: RouteConfig | None) -> None:
        """Make ``slug``'s mount the ``stored`` registration; none stored ends a mount bound from the store."""
        held = mounts.bound.get(slug)
        if stored is not None:
            if held is None or not held.stored or held.config != stored:
                self._bind(mounts, slug, stored, stored=True)
        elif held is not None and held.stored:
            self._drop(mounts, slug)

    @override
    @asynccontextmanager
    async def lifespan(self, app: Starlette) -> AsyncIterator[None]:
        """Close every sub-app opened for the generation that enters it, on exit.

        Every serving generation's FastMCP lifespan enters this one process router's lifespan,
        and the generations overlap while a retiring one closes after its successor started
        serving: each closes its own sub-apps, those still answering a call among them.
        """
        mounts = self._mounts_of(self._app._serving_core)
        try:
            yield
        finally:
            with self._state_lock:
                mounts.bound.clear()
                open_apps = list(mounts.open_apps)
                mounts.open_apps.clear()
            errors: list[Exception] = []
            for open_app in open_apps:
                try:
                    await open_app.aclose()
                except Exception as e:
                    errors.append(e)
            if errors:
                raise ExceptionGroup("sub-MCP app shutdown failures", errors)

    async def __call__(self, scope, receive, send):
        """Dispatch an ASGI request to the sub-app for its ``/app/{slug}`` path."""
        if scope["type"] != "http":
            # A websocket routed under the mount is closed explicitly (policy code
            # 1008) with a log line rather than returned with no ASGI message —
            # which would surface as a hung handshake / app error. Other
            # unrouteable scope types (lifespan) are ignored.
            if scope["type"] == "websocket":
                logger.warning("sub-MCP router received an unsupported websocket scope at %s", scope.get("path"))
                await send({"type": "websocket.close", "code": 1008})
            return

        # 1. SERVE ONLY THE PATH THE GATE DECIDED ON. The access-control gate decides on the
        # canonical form of the path while the router delivers the path as sent, so a
        # spelling with a dot or an empty segment could reach a sub-app under a path the
        # gate judged as another route. Such a path is answered as an unknown route, before
        # anything is looked up, built or dispatched.
        if not sent_path_is_canonical(scope):
            await _not_found(send, b"Unknown Route")
            return

        # 2. FIND THE SLUG in the path relative to this router's own mount (the mount's
        # ``root_path`` removed, whatever host prefix it carries): "/<slug>/<rest>".
        route_path = decoded_request_path(scope)
        _, _, after_root = route_path.partition("/")
        slug, separator, rest = after_root.partition("/")
        if not slug:
            await _not_found(send, b"Missing Slug")
            return

        # 3. GET CONFIG & SERVER
        sub_server = await self._get_or_build_app(slug)
        if sub_server is None:
            await _not_found(send, b"Unknown Route")
            return

        # The sub-app is mounted at "<root_path>/<slug>" and serves the remainder; an
        # ``/app/{slug}`` request itself is the sub-app's root.
        sub_scope = dict(scope)
        sub_scope["path"] = f"/{rest}" if separator else "/"
        sub_scope["root_path"] = f"{scope.get('root_path', '').rstrip('/')}/{slug}"

        # 4. DISPATCH
        # fastmcp installs its auth middleware chain (token-verify + policy
        # resolution) app-level, wrapping the whole Starlette app INCLUDING this
        # mount, so an unauthenticated request is already denied upstream before it
        # reaches here — ``sub_scope`` carries the resolved ``scope["user"]`` /
        # ``scope["auth"]``. Dispatch straight into the sub-server on the rewritten
        # scope; re-applying the chain per request would verify twice.
        await sub_server(sub_scope, receive, send)
