"""httpx helper for the skeleton admin HTTP API.

Success bodies are ``{"data": ...}`` and failures ``{"error": ...}``; this
wrapper unwraps ``data`` for the happy path and, on an unexpected status,
raises an assertion error that includes the raw response body so a failure is
actionable without a re-run. A few public routes (``/universal_webhook``,
``/health``) answer with a different or bare shape — use :meth:`request_raw`
for those."""

from __future__ import annotations

import asyncio
import contextlib
import json as _json
import socket as _socket
import time as _time
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import urlsplit

import httpx

from tai42_e2e_waiting import wait_for_async

# How long a call polls past the reload gate's retriable ``reloading`` rejection, for the
# admin API and the MCP edge alike. A liveness bound (a bound on a hang, not a performance
# limit): twice the slowest legitimate wait measured on the fleet scenarios under host
# load 104-122 on 20 cores, where a worker's reload held the gate for up to 9.9s before
# the call was answered.
RELOAD_GATE_DEADLINE = 20.0

# The read timeout of one admin API call unless the call names its own. A liveness bound:
# twice the slowest legitimate answer measured on the fleet scenarios under host load
# 100-330 on 20 cores, a ``POST /api/fleet/reload-config`` answered after 82.8s (the
# publisher's rebuild plus its wait for every sibling's acknowledgement).
API_READ_TIMEOUT = 170.0


class ApiError(AssertionError):
    """An admin API call returned an unexpected status; carries the body."""


class WorkerLeavingError(ApiError):
    """An admin API call reached a worker that decided to leave: its ``503 leaving`` refusal,
    answered before the change began. ``reason`` is the worker's reason for leaving. That
    worker is not coming back, so the call is not polled past; the caller re-reads the fleet
    and retries on a worker that is not leaving."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _is_reloading(response: httpx.Response) -> bool:
    """Whether a response is the reload gate's retriable ``503 reloading`` rejection —
    the boot-time self-resync (or an in-flight config reload) holding the gate.

    A buffered response is identified by its ``{"reloading": true}`` body. A streaming
    response whose body was never read — the MCP initialize the fastmcp client raises
    ``HTTPStatusError`` on, where ``raise_for_status`` fires before the stream is read
    and the stream then closes unread — exposes no body, so it is identified by the
    ``Retry-After`` header the reload gate is the sole ``503`` to stamp."""
    if response.status_code != 503:
        return False
    try:
        body = response.json()
    except httpx.ResponseNotRead:
        return "retry-after" in response.headers
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("reloading") is True


def _is_leaving(response: httpx.Response) -> bool:
    """Whether a response is a leaving worker's ``503 leaving`` refusal of a change — a
    ``503`` whose JSON body carries the ``leaving`` key naming the worker's reason."""
    if response.status_code != 503:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and "leaving" in body


class ApiClient:
    """Async admin-API client for one server port. Each call opens a short-lived
    connection, so the client is not bound to any event loop."""

    def __init__(self, base_url: str, *, auth_token: str | None = None, timeout: float = API_READ_TIMEOUT) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._headers: dict[str, str] = {}
        if auth_token is not None:
            self._headers["Authorization"] = f"Bearer {auth_token}"

    def with_token(self, auth_token: str) -> ApiClient:
        """A sibling client for the same base URL authenticating as another key."""
        return ApiClient(self._base_url, auth_token=auth_token, timeout=self._timeout)

    def at(self, base_url: str) -> ApiClient:
        """A sibling client for another base URL authenticating as the same key."""
        sibling = ApiClient(base_url, timeout=self._timeout)
        sibling._headers = dict(self._headers)
        return sibling

    async def _sse_lines(self, path: str, headers: dict[str, str] | None) -> AsyncGenerator[str]:
        """Each line of an SSE stream as it arrives. A non-``200`` answer raises :class:`ApiError` with its body."""
        merged = {**self._headers, **(headers or {})}
        async with (
            httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client,
            client.stream("GET", path, headers=merged) as response,
        ):
            if response.status_code != 200:
                await response.aread()
                raise ApiError(f"GET {path} -> {response.status_code}; body: {response.text}")
            async for line in response.aiter_lines():
                yield line

    async def sse_until_idle(self, path: str, *, headers: dict[str, str] | None = None) -> str:
        """The body of an SSE stream read up to its first ``: keepalive`` comment — its replay, the stream gone idle.

        A non-``200`` answer raises :class:`ApiError` with its body.
        """
        lines: list[str] = []
        async with contextlib.aclosing(self._sse_lines(path, headers)) as stream:
            async for line in stream:
                if line.startswith(": keepalive"):
                    break
                lines.append(line)
        return "\n".join(lines)

    async def sse_until_event(
        self,
        path: str,
        event: str,
        *,
        headers: dict[str, str] | None = None,
        reading: asyncio.Event | None = None,
    ) -> str:
        """The body of an SSE stream read up to the first frame whose ``event`` is ``event``, that frame included.

        ``reading`` is set once the first frame arrived. A non-``200`` answer raises :class:`ApiError` with its body.
        """
        lines: list[str] = []
        async with contextlib.aclosing(self._sse_lines(path, headers)) as stream:
            async for line in stream:
                lines.append(line)
                if not line.startswith("data: "):
                    continue
                if reading is not None:
                    reading.set()
                if _json.loads(line[len("data: ") :]).get("event") == event:
                    break
        return "\n".join(lines)

    async def sse_data(self, path: str, *, headers: dict[str, str] | None = None) -> AsyncGenerator[dict[str, Any]]:
        """The JSON of each ``data:`` line of an SSE stream as it arrives, until the stream ends.

        A non-``200`` answer raises :class:`ApiError` with its body.
        """
        async with contextlib.aclosing(self._sse_lines(path, headers)) as stream:
            async for line in stream:
                if line.startswith("data: "):
                    yield _json.loads(line[len("data: ") :])

    @contextlib.asynccontextmanager
    async def post_stream(
        self, path: str, *, json: Any, headers: dict[str, str] | None = None, timeout: float | None = None
    ) -> AsyncGenerator[httpx.Response]:
        """POST ``json`` to ``path`` and yield the response unread, to be read as it streams; closed on exit."""
        merged = {**self._headers, **(headers or {})}
        async with (
            httpx.AsyncClient(base_url=self._base_url, timeout=timeout or self._timeout) as client,
            client.stream("POST", path, json=json, headers=merged) as response,
        ):
            yield response

    async def request_raw(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        timeout: float | None = None,
        retry_on_reloading: bool = True,
        ready_deadline: float = RELOAD_GATE_DEADLINE,
    ) -> httpx.Response:
        """Issue a request and return the raw response (no envelope unwrapping). ``timeout``
        overrides the client default for this ONE call (a slow install/reload POST).

        A request that meets the reload gate's retriable ``503 reloading`` — a worker's
        boot-time self-resync, a sibling's deployment-keys join being applied, an in-flight
        config reload — is polled past on the sanctioned :func:`wait_for_async` interval until
        the worker leaves the gate or ``ready_deadline`` elapses, the retry every real client
        applies to the retriable answer; the deadline raises naming the request. Every other
        answer, a ``503`` that is not the reload gate's included, is returned as answered.
        ``retry_on_reloading=False`` returns the reload gate's refusal itself, for a test that
        asserts the gate."""
        merged = {**self._headers, **(headers or {})}

        async def send() -> httpx.Response:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=timeout or self._timeout) as client:
                return await client.request(method, path, json=json, headers=merged, content=content)

        if not retry_on_reloading:
            return await send()

        async def settled() -> httpx.Response | None:
            response = await send()
            return None if _is_reloading(response) else response

        return await wait_for_async(
            settled, deadline=ready_deadline, message=f"{method} {path} never left the reload gate"
        )

    def post_and_disconnect(self, path: str, *, json: Any = None, hold_seconds: float = 0.0) -> None:
        """Send one POST over a raw socket, hold it open ``hold_seconds``, then close it without
        reading the response.

        Models a caller that hangs up DURING THE SYNC WAIT: the connection stays open long enough
        for the server to accept and record the message and start its turn, then closes before the
        turn finishes, so the door's disconnect probe reads gone at claim time and the answer falls
        to the route's callback. ``hold_seconds`` must cover acceptance and land before the answer
        is ready. Synchronous (a bare socket, no event loop) — the raw-socket leg the async client
        cannot express.
        """

        parts = urlsplit(self._base_url)
        host, port = parts.hostname, parts.port
        if host is None or port is None:
            raise ValueError(f"base url has no host:port to open a raw socket to: {self._base_url!r}")
        body = b"" if json is None else _json.dumps(json).encode()
        header_lines = [
            f"POST {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
            "Connection: close",
            *(f"{name}: {value}" for name, value in self._headers.items()),
        ]
        request = ("\r\n".join(header_lines) + "\r\n\r\n").encode() + body
        sock = _socket.create_connection((host, port), timeout=self._timeout)
        try:
            sock.sendall(request)
            if hold_seconds > 0:
                # Hold the raw socket open for real wall-clock — the point is a client that stays
                # connected through acceptance, then hangs up; there is no condition to poll.
                _time.sleep(hold_seconds)  # noqa: TID251 - the client hangs up after this long; nothing tells it when
        finally:
            sock.close()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        expect: int = 200,
        retry_on_reloading: bool = True,
        ready_deadline: float = RELOAD_GATE_DEADLINE,
        timeout: float | None = None,
    ) -> Any:
        """Issue a request, assert the status, and return the unwrapped
        ``data``. Raises :class:`ApiError` with the body on a status mismatch, and
        :class:`WorkerLeavingError` when the mismatch is a leaving worker's ``503 leaving``.

        The request goes through :meth:`request_raw`, so a reload gate's retriable
        ``503 reloading`` is polled past until ``ready_deadline`` and the status asserted is
        the worker's real answer; ``retry_on_reloading=False`` asserts against the reload
        gate's refusal itself. ``timeout`` overrides the client read timeout for a single
        slow call."""
        response = await self.request_raw(
            method,
            path,
            json=json,
            headers=headers,
            timeout=timeout,
            retry_on_reloading=retry_on_reloading,
            ready_deadline=ready_deadline,
        )
        if response.status_code != expect:
            message = f"{method} {path} -> {response.status_code} (expected {expect}); body: {response.text}"
            if _is_leaving(response):
                raise WorkerLeavingError(message, reason=response.json()["leaving"])
            raise ApiError(message)
        body = response.json()
        if isinstance(body, dict) and "data" in body:
            return body["data"]
        return body

    async def get(
        self,
        path: str,
        *,
        expect: int = 200,
        headers: dict[str, str] | None = None,
        retry_on_reloading: bool = True,
        ready_deadline: float = RELOAD_GATE_DEADLINE,
    ) -> Any:
        return await self.request(
            "GET",
            path,
            expect=expect,
            headers=headers,
            retry_on_reloading=retry_on_reloading,
            ready_deadline=ready_deadline,
        )

    async def post(
        self,
        path: str,
        *,
        json: Any = None,
        expect: int = 200,
        headers: dict[str, str] | None = None,
        retry_on_reloading: bool = True,
        ready_deadline: float = RELOAD_GATE_DEADLINE,
        timeout: float | None = None,
    ) -> Any:
        return await self.request(
            "POST",
            path,
            json=json,
            expect=expect,
            headers=headers,
            retry_on_reloading=retry_on_reloading,
            ready_deadline=ready_deadline,
            timeout=timeout,
        )

    async def put(
        self,
        path: str,
        *,
        json: Any = None,
        expect: int = 200,
        headers: dict[str, str] | None = None,
        retry_on_reloading: bool = True,
        ready_deadline: float = RELOAD_GATE_DEADLINE,
    ) -> Any:
        return await self.request(
            "PUT",
            path,
            json=json,
            expect=expect,
            headers=headers,
            retry_on_reloading=retry_on_reloading,
            ready_deadline=ready_deadline,
        )

    async def delete(
        self,
        path: str,
        *,
        json: Any = None,
        expect: int = 200,
        headers: dict[str, str] | None = None,
        retry_on_reloading: bool = True,
        ready_deadline: float = RELOAD_GATE_DEADLINE,
    ) -> Any:
        return await self.request(
            "DELETE",
            path,
            json=json,
            expect=expect,
            headers=headers,
            retry_on_reloading=retry_on_reloading,
            ready_deadline=ready_deadline,
        )


async def refusal_of(
    api: ApiClient,
    method: str,
    path: str,
    *,
    json: Any = None,
    content: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """The status and the error the API answers a request with."""
    answer = await api.request_raw(method, path, json=json, content=content, headers=headers)
    return answer.status_code, answer.json()["error"]
