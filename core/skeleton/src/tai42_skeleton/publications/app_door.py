"""The door of a published app: a visitor's request carried to the app's port, and the app's answer carried back."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterable
from typing import Final

import httpcore
from starlette.requests import ClientDisconnect, Request
from starlette.types import Message, Receive, Scope, Send
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.sandbox import SandboxError, SandboxSession, SandboxSessionNotRunningError
from tai42_kit.sandbox.port_stream import PortBackend, PortClosedError

from tai42_skeleton.access_control.path_canon import sent_request_path
from tai42_skeleton.publications.app_runtime import AppDidNotStartError, AppUp, LaneVersion, app_up, app_up_again
from tai42_skeleton.publications.publishing_read import publishing_facts
from tai42_skeleton.publications.visitor_pages import (
    APP_DID_NOT_START,
    APP_UNAVAILABLE,
    NOTHING_HERE,
    VisitorCase,
    not_served,
    visitor_page,
)

logger = logging.getLogger(__name__)

_MAX_IDLE_CONNECTIONS: Final = 10
_IDLE_CONNECTION_SECONDS: Final = 60
_TOUCH_SECONDS: Final = 60

# What the pool raises where the app gives no whole answer.
_NO_ANSWER: Final = (httpcore.NetworkError, httpcore.ProtocolError, httpcore.TimeoutException)

# The headers of one connection, never of the request or the answer it carries.
_HOP_BY_HOP: Final = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"proxy-connection",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)
_FORWARDED: Final = frozenset({b"x-forwarded-for", b"x-forwarded-proto", b"x-forwarded-host"})

_Headers = list[tuple[bytes, bytes]]

# This worker's connections to each app's sandbox, by its session's id, which a sleep and a wake keep.
_pools: dict[str, httpcore.AsyncConnectionPool] = {}


async def serve_app(scope: Scope, receive: Receive, send: Send, *, app: LaneVersion) -> None:
    """Answer an HTTP request with what ``app`` answers, brought up first where it is not up.

    A request that gets no answer of the app's gets the page of its case. An answer that fails once it has begun
    raises, so that the server drops the visitor's connection.
    """
    request = Request(scope, receive)
    path = sent_request_path(scope)
    if path is None or "upgrade" in request.headers:
        await visitor_page(not_served(501))(scope, receive, send)
        return
    answering = False

    async def answer(message: Message) -> None:
        nonlocal answering
        answering = True
        await send(message)

    try:
        await _carry(request, path, answer, app)
    except ClientDisconnect:
        # Nobody is left to answer.
        return
    except RecordOutOfReachError as failed:
        # The publication was deleted since the request found it.
        await _answer_without_the_app(request, send, app, NOTHING_HERE, failed, answering=answering)
    except (AppDidNotStartError, *_NO_ANSWER) as failed:
        await _answer_without_the_app(request, send, app, APP_DID_NOT_START, failed, answering=answering)
    except (UnavailableError, SandboxError) as failed:
        await _answer_without_the_app(request, send, app, APP_UNAVAILABLE, failed, answering=answering)


async def _answer_without_the_app(
    request: Request, send: Send, app: LaneVersion, case: VisitorCase, failed: Exception, *, answering: bool
) -> None:
    """Answer the page of ``case``; where the app's answer has begun, raise what ended it."""
    if answering:
        raise failed
    logger.warning("publications: the %s app of %s did not answer: %s", app.lane, app.record.name, failed)
    await visitor_page(case)(request.scope, request.receive, send)


async def _carry(request: Request, path: str, answer: Send, app: LaneVersion) -> None:
    """Carry the request to the app, which is started once where the request's own connection finds it is not up."""
    up = await app_up(app)
    try:
        await _exchange_in_use(request, path, answer, up)
    except httpcore.ConnectError as refused:
        if not _is_not_up(refused):
            raise
    else:
        return
    await _exchange_in_use(request, path, answer, await app_up_again(app, up))


def _is_not_up(refused: httpcore.ConnectError) -> bool:
    """Whether nothing listens on the port, or the sandbox has no compute up; nothing of the request was sent."""
    # The pool clears the cause of what it raises and leaves the context.
    return isinstance(refused, PortClosedError) or isinstance(refused.__context__, SandboxSessionNotRunningError)


async def _exchange_in_use(request: Request, path: str, answer: Send, up: AppUp) -> None:
    """Run the exchange to its end with the sandbox kept in use, or until the visitor leaves."""
    body_read = asyncio.Event()
    exchange = asyncio.create_task(_exchange(request, path, answer, up, body_read))
    left = asyncio.create_task(_visitor_left(request, body_read))
    in_use = asyncio.create_task(_keep_in_use(up.session))
    tasks = (exchange, left, in_use)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        ended = next(task for task in tasks if task.done())
        await ended
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _exchange(request: Request, path: str, answer: Send, up: AppUp, body_read: asyncio.Event) -> None:
    """Send the app the request and the visitor the app's answer, each part as it comes."""
    query = request.scope.get("query_string", b"")
    target = path.encode("ascii") + (b"?" + query if query else b"")
    async with _pool_of(up.session).stream(
        request.method,
        # The host is unread: the pool's connections go to the port in the sandbox.
        httpcore.URL(scheme=b"http", host=b"app", port=up.port, target=target),
        headers=_request_headers(request),
        content=_body(request, body_read) if _has_body(request) else None,
    ) as response:
        # An app may answer before it has read the body, whose rest is then read by nobody.
        body_read.set()
        await answer(
            {
                "type": "http.response.start",
                "status": response.status,
                "headers": _end_to_end(response.headers),
            }
        )
        async for part in response.aiter_stream():
            await answer({"type": "http.response.body", "body": part, "more_body": True})
    # Once the connection is back in the pool: the server reports the visitor as gone as soon as the answer has ended.
    await answer({"type": "http.response.body", "body": b"", "more_body": False})


async def _visitor_left(request: Request, body_read: asyncio.Event) -> None:
    """Return once the visitor's connection has ended, watched from the end of the request's body on."""
    if _has_body(request):
        await body_read.wait()
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _keep_in_use(session: SandboxSession) -> None:
    """Start the sandbox's idle time anew every minute."""
    while True:
        await asyncio.sleep(_TOUCH_SECONDS)
        await session.touch()


def _pool_of(session: SandboxSession) -> httpcore.AsyncConnectionPool:
    """The connections of this worker to the app in ``session``, as many as there are requests side by side."""
    pool = _pools.get(session.id)
    if pool is None:
        pool = _pools[session.id] = httpcore.AsyncConnectionPool(
            max_connections=None,
            max_keepalive_connections=_MAX_IDLE_CONNECTIONS,
            keepalive_expiry=_IDLE_CONNECTION_SECONDS,
            network_backend=PortBackend(session),
        )
    return pool


def _has_body(request: Request) -> bool:
    return "content-length" in request.headers or "transfer-encoding" in request.headers


async def _body(request: Request, body_read: asyncio.Event) -> AsyncIterator[bytes]:
    async for part in request.stream():
        yield part
    body_read.set()


def _request_headers(request: Request) -> _Headers:
    """The visitor's headers for the app, with who asked, by which scheme and at which host."""
    peer = [] if request.client is None else [request.client.host]
    forwarded_for = ", ".join([*request.headers.getlist("x-forwarded-for"), *peer])
    return [
        *((name, value) for name, value in _end_to_end(request.headers.raw) if name not in _FORWARDED),
        (b"x-forwarded-for", forwarded_for.encode("latin-1")),
        (b"x-forwarded-proto", publishing_facts().scheme.encode("ascii")),
        (b"x-forwarded-host", request.headers["host"].encode("latin-1")),
    ]


def _end_to_end(headers: Iterable[tuple[bytes, bytes]]) -> _Headers:
    """``headers``, their names in lower case, but those of one connection and those its ``Connection`` names."""
    lowered = [(name.lower(), value) for name, value in headers]
    named = {option.strip().lower() for name, value in lowered if name == b"connection" for option in value.split(b",")}
    return [(name, value) for name, value in lowered if name not in _HOP_BY_HOP | named]


__all__ = ["serve_app"]
