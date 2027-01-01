"""The life of one served app: its lifespan is entered, its running calls are counted, and it is closed.

A sub-app that no mount is bound to any more goes on answering the calls that run on it, so its
close waits for them (:class:`RunningCalls`). Its generation's end closes it whatever still runs.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from contextlib import AbstractAsyncContextManager, suppress
from typing import TYPE_CHECKING, Any, Protocol, override

from fastmcp.server.middleware import Middleware

from tai42_skeleton.app.admission import current_admission
from tai42_skeleton.app.transport_stream import transport_session_ender

if TYPE_CHECKING:
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from starlette.types import ASGIApp, Receive, Scope, Send


class LifespanApp(Protocol):
    """An app with a lifespan to enter, called with the app itself."""

    @property
    def lifespan(self) -> Callable[[Any], AbstractAsyncContextManager[Any]]:
        """Open the app's lifespan."""
        ...


def app_whose_lifespan_runs(app: ASGIApp) -> Any:
    """The app whose lifespan runs ``app``: the one a wrapper around it names, else ``app`` itself."""
    return getattr(app, "mcp_lifespan_app", app)


class SubAppLifespan:
    """Runs a sub-app's fastmcp lifespan (enter AND exit) inside ONE dedicated task.

    fastmcp's server sets a ``_current_server`` ContextVar with a token when its
    lifespan is entered and ``token.reset()``s it when the lifespan exits. A
    ContextVar token can only be reset in the SAME ``contextvars.Context`` it was
    set in, and every asyncio task runs in its own copied context. A sub-app
    lifespan is entered LAZILY on the first request (that request task's context)
    but torn down LATER on a ``DELETE`` (a different request task's context, even
    on the same loop); resetting the token from that different context raises
    ``ValueError: <Token ...> was created in a different Context``, which surfaces
    as ``RuntimeError: Unexpected ASGI message 'http.response.start' sent, after
    response already completed`` and a 500 on the DELETE.

    Holding the whole ``async with sub_app.lifespan(...)`` open inside one
    long-lived task keeps enter and exit in the SAME context: the task enters the
    lifespan, parks until asked to stop, then exits the lifespan — all in its own
    context, so the token reset is always valid. Requests are served from other
    tasks against the same session-manager task group; only the enter/exit contexts
    live in the dedicated task. The task is created on, and ``aclose()`` is awaited
    on, the loop that serves the sub-app, keeping the lifespan enter and close on
    that one loop.
    """

    def __init__(self, sub_app: LifespanApp) -> None:
        """Hold ``sub_app`` and the events/state its dedicated lifespan task coordinates on."""
        self._sub_app = sub_app
        # How ``sub_app``'s transport ends the sessions it serves outside its lifespan (an
        # SSE app's, recorded when it was assembled); ``None`` for every other app.
        self._end_sessions = transport_session_ender(sub_app)
        self._started = asyncio.Event()
        self._stop = asyncio.Event()
        # Holds an enter failure (raised by start) OR a teardown failure (raised by
        # aclose): the run task stores it here and re-raises so the awaiter sees it.
        self._error: BaseException | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Enter the lifespan in a dedicated task and block until it is live.

        Raises if the lifespan enter failed, by which point the run task has already
        unwound the half-opened lifespan — so a caller need not clean up after a
        failed ``start()``. A cancellation while waiting for the enter (e.g. the
        request driving a lazy build is cancelled) cancels and reaps the dedicated
        task before re-raising, so its half-opened lifespan is unwound and the task
        is never orphaned — the caller holds no reference to reap it once ``start()``
        raises.
        """
        self._task = asyncio.create_task(self._run())
        try:
            await self._started.wait()
        except BaseException:
            # Cancelled (or otherwise interrupted) before the lifespan came live:
            # the dedicated task is not tied to this awaiter's cancellation, so cancel
            # and await it here to unwind its (possibly half-opened) lifespan rather
            # than leaking it parked on _stop forever, then re-raise.
            self._task.cancel()
            with suppress(BaseException):
                await self._task
            raise
        if self._error is not None:
            # Enter failed; the run task has already finished unwinding. Awaiting it
            # re-raises the failure and consumes the task's exception so it is not
            # reported as never-retrieved.
            await self._task

    async def _run(self) -> None:
        try:
            async with self._sub_app.lifespan(self._sub_app):
                self._started.set()
                await self._stop.wait()
        except BaseException as exc:
            # An enter failure (before _started is set) OR a teardown failure. Record
            # it, unblock a start() still waiting on enter, and re-raise so the task
            # carries the exception for aclose()/start() to surface.
            self._error = exc
            self._started.set()
            raise

    async def aclose(self) -> None:
        """End the app's transport sessions, then exit the lifespan task and await it, re-raising a teardown failure.

        An SSE app's sessions run inside their own streams, outside the lifespan, so they are
        ended first (:func:`~tai42_skeleton.app.transport_stream.bind_sse_session_ender`); the
        lifespan exits even when ending them fails. Idempotent — a second call just
        re-observes the finished task.
        """
        if self._task is None:
            return
        end_sessions = None if self._stop.is_set() else self._end_sessions
        try:
            if end_sessions is not None:
                await end_sessions()
        finally:
            self._stop.set()
            # Await the run task so the lifespan's ``__aexit__`` (its ContextVar reset)
            # runs to completion in the task/context that entered it. A teardown failure
            # re-raises here (the run task carries it), preserving the "a failed teardown
            # is never reported as clean" contract the callers rely on.
            await self._task


class RunningCalls:
    """The calls running on one sub-app, each kept as the event set once it has answered."""

    def __init__(self) -> None:
        """Start with no call running."""
        self._ends: set[asyncio.Event] = set()

    def add(self, ended: asyncio.Event) -> None:
        """Count a call until ``ended`` is set."""
        self._ends = {end for end in self._ends if not end.is_set()} | {ended}

    async def answered(self) -> None:
        """Wait until no call runs, those that start meanwhile included."""
        while running := [end for end in self._ends if not end.is_set()]:
            for end in running:
                await end.wait()


class RunningCallsMiddleware(Middleware):
    """Counts each call of a session served on a long-lived stream (SSE) as running on its sub-app.

    Such a call answers on its session's stream after its message ``POST`` was answered; its
    admission record ends once the reply is written. Registered inside the middleware that admits it.
    """

    def __init__(self, calls: RunningCalls) -> None:
        """Bind the sub-app's running calls."""
        self._calls = calls

    @override
    async def on_request(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Count the call when it runs on a stream, then run it."""
        admitted = current_admission()
        if admitted is not None and admitted.kind == "session_call":
            self._calls.add(admitted.finished)
        return await call_next(context)


class OpenSubApp:
    """A built sub-app whose lifespan is entered, on the loop it is served and closed on."""

    def __init__(self, asgi_app: ASGIApp, lifespan: SubAppLifespan, calls: RunningCalls) -> None:
        """Hold the app and its entered ``lifespan``; made on the loop that entered it."""
        self.asgi_app = asgi_app
        self.calls = calls
        self._lifespan = lifespan
        self._loop = asyncio.get_running_loop()
        # Holds the closing task, which the loop itself keeps only weakly.
        self._closing: Future[None] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one request, counted as a running call until it ends.

        A ``GET`` is not counted: it is the transport's server-to-client stream, which ends only
        with its session.
        """
        if scope["method"] == "GET":
            await self.asgi_app(scope, receive, send)
            return
        ended = asyncio.Event()
        self.calls.add(ended)
        try:
            await self.asgi_app(scope, receive, send)
        finally:
            ended.set()

    def run_on_its_loop(self, closing: Coroutine[Any, Any, None]) -> None:
        """Start ``closing`` on the app's loop, from any loop, in a context that carries nothing of the caller's."""
        self._closing = contextvars.Context().run(asyncio.run_coroutine_threadsafe, closing, self._loop)

    async def aclose(self) -> None:
        """End the app's sessions and exit its lifespan; a second call observes the first's outcome."""
        await self._lifespan.aclose()
