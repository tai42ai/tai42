"""Public ASGI application factory for a user-owned tai server process.

``create_app`` is the programmatic entry point for embedding the tai MCP
application inside a host-owned ASGI process — a plain ``uvicorn main:app`` run or
a mount inside an existing FastAPI/Starlette host:

```python
from tai42_skeleton.asgi import create_app

app = create_app(manifest_path="manifest.yml")
```

The returned Starlette app carries the full worker lifespan (manifest load,
``app_context``, transport selection, and the inner FastMCP lifespan), so an ASGI
server runs it exactly as the runtime CLI serves its own workers.

A host that mounts the app must enter ``lifespan(app)`` in its own lifespan, else
every request is answered 503: Starlette does not run a mounted app's lifespan.

One app per process. The ``tai42_app`` contract handle and the built app are
process-global singletons, so a second ``create_app`` lifespan entered while one
is already active raises loudly rather than silently rebinding the handle;
sequential lifespans in one process (enter -> exit -> enter) stay legal.

Deliberately CLI-owned and absent here: root-logger configuration (an embedded
app never touches the host's logging), the Prometheus multiprocess metrics
environment (the embedded app serves its own in-app ``/metrics`` route, rendering
this process's default registry or, where the host has set
``PROMETHEUS_MULTIPROC_DIR``, the merged directory; it neither sets that variable nor
wipes the directory), keeping the worker's inherited descriptors (its listening
socket, its supervisor's pipes) from the processes it starts, and process-fleet
orchestration. Fleet config-reload fan-out is the app's internal
worker bus: an embedded worker joins it like any other process when
``TAI_BUS_REDIS_URL`` is set (the rules cannot count sibling processes in an
embedded host, so set it in any multi-process embed). Sub-MCP registrations are
shared across processes only through their own store, so a multi-process embed also
sets ``SUB_MCP_REDIS_URL`` (or ``TAI_DEFAULT_REDIS_URL``), and hooks likewise through
``HOOKS_REDIS_URL`` (or ``TAI_DEFAULT_REDIS_URL``). The lifespan's workers-need-bus and
workers-need-stores rules read the worker count ``tai serve`` stamps in ``TAI_SERVE_WORKERS``; an embedded
host does not set it, so each process counts as one worker and those rules never
refuse here — and the stored files' records, kept without the skeleton database by one
process alone, would be written by every process of the embed: a multi-process embed
configures the skeleton database (``TAI_DATABASE_<NAME>_PG_PASSWORD``) for them as it sets
the bus and the stores above. The lifespan refuses a manifest that registers a task backend over an
in-memory hooks registry at any process count.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING, Literal, get_args
from uuid import uuid4

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount
from starlette.types import ASGIApp

from tai42_skeleton.app import epoch
from tai42_skeleton.app.admission import EpochAdmissionApp
from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.stream_shutdown_watch import start_stream_shutdown_watch
from tai42_skeleton.app.sub_mcp_lifespan import SubAppLifespan
from tai42_skeleton.config.config_mode import config_mode
from tai42_skeleton.publications.surface import PublishedSurface

if TYPE_CHECKING:
    from starlette.types import ASGIApp

__all__ = ["Transport", "create_app", "lifespan"]

logger = logging.getLogger(__name__)

Transport = Literal["http", "streamable-http", "sse"]

_VALID_TRANSPORTS = get_args(Transport)

# Marker naming the active app's manifest in the one-app guard message when that
# app was created without an explicit ``manifest_path`` (its manifest resolves
# from the environment / config dir at lifespan start).
_ENV_RESOLVED_MARKER = "<env-resolved manifest>"

# One-app-per-process guard. ``_guard_lock`` makes the claim and the release
# atomic so two lifespans entering from different threads cannot both pass the
# check and rebind the process-global handle. ``_app_active`` is the token;
# ``_active_manifest_marker`` names the holder's manifest for the raise message.
_guard_lock = threading.Lock()
_app_active = False
_active_manifest_marker = ""


def _claim_app_token(manifest_path: str | None) -> str | None:
    """Claim the one-app token and stamp the manifest env under ``_guard_lock``.

    Returns the saved ``TAI_MANIFEST_PATH`` (``None`` when unset or no manifest path)
    for the release to restore. Made and stamped under the one lock so two lifespans
    cannot both pass the check; a stamp failure rolls the claim back and re-raises so
    it never wedges the guard, leaving the untouched env with nothing to restore.
    """
    global _app_active, _active_manifest_marker

    saved_manifest_env: str | None = None
    with _guard_lock:
        if _app_active:
            raise RuntimeError(
                "a tai app lifespan is already active in this process; the tai42_app handle "
                "and the built app are process-global singletons (one app per process). "
                f"The active app's manifest is {_active_manifest_marker}."
            )
        _app_active = True
        _active_manifest_marker = manifest_path if manifest_path is not None else _ENV_RESOLVED_MARKER
        if manifest_path is not None:
            saved_manifest_env = os.environ.get("TAI_MANIFEST_PATH")
            try:
                os.environ["TAI_MANIFEST_PATH"] = manifest_path
            except Exception:
                _app_active = False
                _active_manifest_marker = ""
                raise
    return saved_manifest_env


def _release_app_token(manifest_path: str | None, saved_manifest_env: str | None) -> None:
    """Release the one-app token and restore the manifest env under ``_guard_lock``.

    A failed boot never wedges the process, and a later no-param app resolves the
    config-dir default rather than this app's path.
    """
    global _app_active, _active_manifest_marker
    with _guard_lock:
        if manifest_path is not None:
            if saved_manifest_env is not None:
                os.environ["TAI_MANIFEST_PATH"] = saved_manifest_env
            else:
                os.environ.pop("TAI_MANIFEST_PATH", None)
        _app_active = False
        _active_manifest_marker = ""


def _build_platform_app(app, transport: Transport, stateless_http: bool):
    """Build the platform's own serving app for the selected transport."""
    if transport == "sse":
        logger.info("Initializing Legacy SSE App")
        return app.sse_app()
    if stateless_http:
        logger.info("Initializing stateless Streamable HTTP App")
        return app.http_app(stateless_http=True)
    logger.info("Initializing Streamable HTTP App")
    return app.http_app()


def _build_inner_app(app, transport: Transport, stateless_http: bool) -> ASGIApp:
    """Build the inner serving app: the published surface before the platform's own app."""
    return PublishedSurface(_build_platform_app(app, transport, stateless_http))


async def _enter_boot_serving_app(
    build_inner_app: Callable[[], ASGIApp], app_state: dict, *, stateless_http: bool
) -> None:
    """Enter the boot epoch's FastMCP lifespan and point the dispatch slot at it.

    The lifespan is entered through a dedicated-task supervisor (not a hand-entered
    ``async with``): the FastMCP lifespan initialises the streamable-http
    session-manager task group, the mounted dispatch swallows the lifespan scope, and
    a profile apply must be able to close THIS lifespan from the swap task — which only
    the supervisor's one-task/one-context pattern allows. ``finalize`` records the
    lifespan-bearing FastMCP app as ``mcp_lifespan_app`` so the lifespan is entered even
    when middleware wraps ``inner_app``; that app is also the boot generation's serving
    surface (every request's scope points at it). The boot serving app is attached wrapped
    in this generation's admission counter so a later retire drains its work, together with
    ``build_inner_app``, which every rebuilt generation builds its serving app with, and
    ``stateless_http``, which the streamable-HTTP sub-MCP apps are built with.
    """
    inner_app = build_inner_app()
    boot_epoch = epoch.current_epoch()
    lifespan_app = getattr(inner_app, "mcp_lifespan_app", inner_app)
    boot_epoch.record_serving_surface(lifespan_app)
    if getattr(lifespan_app, "lifespan", None) is not None:
        supervisor = SubAppLifespan(lifespan_app)
        await supervisor.start()
        boot_epoch.supervisor = supervisor
    epoch.attach_boot_serving_app(
        EpochAdmissionApp(inner_app, boot_epoch), app_state, build_inner_app, stateless_http=stateless_http
    )


@asynccontextmanager
async def _worker_lifespan(
    manifest_path: str | None,
    transport: Transport,
    stateless_http: bool,
    app_state: dict,
    _app: Starlette,
) -> AsyncIterator[None]:
    """Run the worker lifespan.

    Claim the one-app token, build the app singleton, enter ``app_context`` and the
    inner FastMCP lifespan, start the loop's event-stream shutdown watch, and release
    the token on exit.
    """
    saved_manifest_env = _claim_app_token(manifest_path)
    try:
        app = build_app()
        logger.info("Configuration mode: %s", config_mode())
        # Build the worker bus, bridge the persisted env store into ``os.environ`` and
        # resolve the manifest under it in one seam, so a store-only ``!ENV ${VAR}``
        # marker resolves to its real value before ``start()`` probes any mount.
        manifest = await app.lifecycle.read_boot_manifest()
        async with app.app_context(manifest):
            # The boot serving app is handed straight to the dispatch slot: this frame stays
            # suspended for the whole process, so it keeps no reference to a generation a
            # reload later retires.
            await _enter_boot_serving_app(
                partial(_build_inner_app, app, transport, stateless_http), app_state, stateless_http=stateless_http
            )
            # Before the worker admits a request, so no request's context reaches the
            # loop-lifetime watch every streaming response relies on.
            await start_stream_shutdown_watch()
            yield
    except Exception:
        logger.exception("Worker application lifespan failed")
        raise
    finally:
        # The serving generation (and its FastMCP lifespan) is dropped by
        # ``app_context`` on its own exit, above.
        _release_app_token(manifest_path, saved_manifest_env)


class _DispatchApp:
    """Mounted sub-app that forwards requests to the built inner app.

    Answers 503 until the lifespan populates the shared ``app_state`` it holds.
    """

    def __init__(self, app_state: dict) -> None:
        self._app_state = app_state

    async def __call__(self, scope, receive, send) -> None:
        # The outer Starlette app owns the lifespan (``_worker_lifespan``). If a
        # server delivers a lifespan scope to this mounted sub-app anyway, swallow
        # it here: the request paths below speak HTTP and would emit an invalid
        # response against a lifespan scope.
        if scope["type"] == "lifespan":
            return

        if "app" not in self._app_state:
            response = JSONResponse({"error": "Service Unavailable", "detail": "Initializing..."}, status_code=503)
            await response(scope, receive, send)
            return

        try:
            await self._app_state["app"](scope, receive, send)
        except Exception as exc:
            # A normal API exception is caught by the base app's own
            # ServerErrorMiddleware, which commits the generic {"error",
            # "error_id"} envelope and stamps that id on the exception before
            # re-raising it here. When that id is present the response is already
            # sent and logged under it — do not re-log or attempt a second send.
            handled_id = getattr(exc, "error_id", None)
            if handled_id is not None:
                return
            # Backstop for an exception raised OUTSIDE the base app's handler (an
            # outer finalize wrapper, or dispatch itself): mint a correlation id,
            # log the traceback under it, and commit the same generic envelope.
            error_id = uuid4().hex
            logger.exception("Error processing request in mcp app [error_id=%s]", error_id)
            try:
                # Fixed generic body: internal exception text (hosts,
                # paths) must never reach the client.
                response = JSONResponse({"error": "Internal Server Error", "error_id": error_id}, status_code=500)
                await response(scope, receive, send)
            except RuntimeError:
                # The response already started before the failure — nothing
                # more can be sent on this connection. The original error is
                # logged above; record the double-fault too.
                logger.warning(
                    "could not send the 500 response; response already started [error_id=%s]",
                    error_id,
                    exc_info=True,
                )


def create_app(
    manifest_path: str | None = None,
    *,
    transport: Transport = "http",
    stateless_http: bool = False,
) -> Starlette:
    """Build the public ASGI app for a user-owned process.

    One app per process: the returned app's lifespan claims a process-global
    one-app token, and a second lifespan entered while one is active raises. The
    ``transport`` and ``stateless_http`` arguments are validated at call time.

    Args:
        manifest_path: The manifest this app loads. Omit it to let the existing
            environment / config-dir resolution apply.
        transport: The MCP transport to serve.
        stateless_http: Run an http/streamable-http transport in fastmcp's
            stateless mode. Has no ``sse`` equivalent, so pairing it with the
            ``sse`` transport is rejected at call time.

    Returns:
        A Starlette app whose lifespan claims the one-app token, stamps the
        manifest env, builds the app singleton, enters ``app_context`` and the
        inner FastMCP lifespan, and releases the token (restoring the env) on exit.
    """
    if transport not in _VALID_TRANSPORTS:
        raise ValueError(
            f"transport must be one of {', '.join(repr(t) for t in _VALID_TRANSPORTS)}; got {transport!r}."
        )
    if stateless_http and transport == "sse":
        raise ValueError(
            "stateless_http requires an http transport ('http' or 'streamable-http'); "
            "the 'sse' transport has no stateless mode."
        )

    app_state: dict = {}
    return Starlette(
        lifespan=partial(_worker_lifespan, manifest_path, transport, stateless_http, app_state),
        routes=[Mount("/", app=_DispatchApp(app_state))],
    )


def lifespan(app: Starlette):
    """Return a ``create_app`` app's lifespan context manager for composing into a host lifespan.

    Mounting the factory app is not enough on its own: Starlette does not run a
    mounted sub-app's lifespan, so the host must run it. Enter the returned context
    manager inside the host's own lifespan so the tai app's worker startup (manifest
    load, ``app_context``, transport selection, the inner FastMCP lifespan) runs for
    the host process's lifetime.

    Args:
        app: A ``create_app`` result whose lifespan the host runs.

    Returns:
        The app's lifespan context manager (``app.router.lifespan_context(app)``),
        to be entered inside the host lifespan.
    """
    return app.router.lifespan_context(app)
