"""A published app's door: what a request and an answer carry through it, over a sandbox that runs on this host."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import httpcore
import pytest
from starlette.types import Message
from tai42_contract.errors import UnavailableError
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.publications import (
    PUBLICATION_KIND,
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
)
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxError,
    SandboxSession,
    SandboxSessionSpec,
)
from tai42_contract.versioning.models import ActiveVersion
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, poll_until_blocking

from tai42_skeleton.middleware.body_limit import call_with_body_bound
from tai42_skeleton.publications import app_door
from tai42_skeleton.publications.app_door import serve_app
from tai42_skeleton.publications.app_runtime import AppDidNotStartError, AppUnavailableError, AppUp, LaneVersion
from tai42_skeleton.publications.publishing_read import PublishingFacts
from tai42_skeleton.publications.store import PublicationRecord
from tai42_skeleton.publications.visitor_pages import not_served, visitor_page

from .._fakes.host_run_sandbox import HostRunSandbox, HostRunSession, host_run_sandbox

ENVIRONMENT = PreparedEnvironment(image="app@sha256:" + "a" * 64, home_path="/home/sandbox")
SPEC = SandboxSessionSpec(
    prepared_environment=PreparedEnvironmentRef(cache_key=ENVIRONMENT.cache_key),
    workspace_key="publication-7",
    durability="persistent",
    home_path=ENVIRONMENT.home_path,
    ttl_seconds=1800,
)
SIDE_BY_SIDE = 12


class _Handler(BaseHTTPRequestHandler):
    """An HTTP/1.1 app that keeps its connections and answers by the path asked for."""

    protocol_version = "HTTP/1.1"

    @property
    def _app(self) -> _AppServer:
        assert isinstance(self.server, _AppServer)
        return self.server

    def do_GET(self) -> None:
        if self.path == "/stream":
            self._stream()
        elif self.path == "/silent":
            self._app.asked.set()
            self._app.next_part.acquire()
            self.close_connection = True
        elif self.path == "/together":
            self._app.together.wait(WAIT_TIMEOUT_S)
            self._answer(b"together")
        elif self.path == "/headers":
            self.send_response(404)
            for name, value in (
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
                ("Connection", "keep-alive, X-Hop"),
                ("X-Hop", "1"),
                ("Keep-Alive", "timeout=5"),
                ("Content-Length", "4"),
            ):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b"none")
        else:
            self._echo()

    do_PATCH = do_GET

    def _echo(self) -> None:
        """Answer with the request as it arrived."""
        arrived = {
            "method": self.command,
            "target": self.path,
            "headers": [[name.lower(), value] for name, value in self.headers.items()],
            "body": self._body().decode(),
        }
        self._answer(json.dumps(arrived).encode())

    def _body(self) -> bytes:
        if self.headers["Transfer-Encoding"] != "chunked":
            return self.rfile.read(int(self.headers["Content-Length"] or 0))
        body = b""
        while size := int(self.rfile.readline(), 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        self.rfile.readline()
        return body

    def _answer(self, body: bytes) -> None:
        self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    def _stream(self) -> None:
        self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        for part in (b"first", b"second"):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self._app.next_part.acquire()
        self.wfile.write(b"0\r\n\r\n")

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Keep the per-request log off the test output."""


class _AppServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.next_part = threading.Semaphore(0)
        self.together = threading.Barrier(SIDE_BY_SIDE)
        self.asked = threading.Event()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A connection the door ended is no failure of the server's."""


@pytest.fixture
def server() -> Iterator[_AppServer]:
    server = _AppServer()
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    try:
        yield server
    finally:
        server.next_part.release(100)
        server.shutdown()
        server.server_close()
        poll_until_blocking(lambda: not serving.is_alive())


class _Lane:
    """The lane's sandbox and what stands in for its start: ``port`` is where the app listens."""

    def __init__(self, sandbox: HostRunSandbox, session: SandboxSession, port: int) -> None:
        self.sandbox = sandbox
        self.session = session
        self.port = port
        self.asked = 0
        self.asked_again = 0
        self.start: Callable[[], Awaitable[None]] | None = None
        self.refusal: Exception | None = None

    async def up(self, _app: LaneVersion) -> AppUp:
        self.asked += 1
        if self.refusal is not None:
            raise self.refusal
        return AppUp(self.session, self.port, None)

    async def up_again(self, _app: LaneVersion, _closed: AppUp) -> AppUp:
        self.asked_again += 1
        if self.start is not None:
            await self.start()
        return AppUp(self.session, self.port, None)

    @property
    def relays(self) -> list[Any]:
        """Every relay started in the sandbox, in the order of their starts."""
        computes = [compute for compute in self.sandbox.sessions.values() if isinstance(compute, HostRunSession)]
        return [handle for compute in computes for handle in compute._handles]

    @property
    def connections(self) -> list[Any]:
        return app_door._pools[self.session.id].connections


@pytest.fixture
async def lane(
    monkeypatch: pytest.MonkeyPatch, ledger_redis: object, open_reach: None, tmp_path: Path, server: _AppServer
) -> AsyncIterator[_Lane]:
    monkeypatch.setattr(
        app_door, "publishing_facts", lambda: PublishingFacts("pages.example", "setting", "https", None, "tai.example")
    )
    monkeypatch.setattr(app_door, "_pools", {})
    async with host_run_sandbox(monkeypatch, tmp_path) as sandbox:
        await sandbox.prepare_environment(ENVIRONMENT)
        lane = _Lane(sandbox, await sandbox.create_session(SPEC), server.server_port)
        monkeypatch.setattr(app_door, "app_up", lane.up)
        monkeypatch.setattr(app_door, "app_up_again", lane.up_again)
        yield lane
        for pool in app_door._pools.values():
            await pool.aclose()


def _app() -> LaneVersion:
    body = PublicationVersionBody(kind="app", store="store-1", environment=ENVIRONMENT, start="serve", port=8000)
    record = PublicationRecord(7, "status", PublicationOwnership(owner="alice"), ActiveVersion(7, 1, body))
    return LaneVersion(
        record=record,
        settings=PublicationSettings(),
        lane="live",
        number=1,
        body=body,
        environment=ENVIRONMENT,
        start="serve",
        port=8000,
        folder="site",
        archive="publications/one.tar",
    )


class _Visit:
    """One request to the door and what the visitor gets of its answer."""

    def __init__(
        self,
        target: str,
        *,
        method: str = "GET",
        headers: tuple[tuple[str, str], ...] = (),
        body: tuple[bytes, ...] = (),
    ) -> None:
        path, _, query = target.partition("?")
        sent = [("host", "status.pages.example"), *headers]
        self.scope = {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [(name.encode(), value.encode()) for name, value in sent],
            "client": ("192.0.2.7", 50000),
        }
        parts = body or (b"",)
        self._unsent: list[Message] = [
            {"type": "http.request", "body": part, "more_body": at < len(parts)} for at, part in enumerate(parts, 1)
        ]
        self.leaves = asyncio.Event()
        self.sent: list[Message] = []

    async def receive(self) -> Message:
        if self._unsent:
            return self._unsent.pop(0)
        await park_until(self.leaves)
        return {"type": "http.disconnect"}

    async def send(self, message: Message) -> None:
        self.sent.append(message)
        if self.ended:
            # As a server does: a request whose answer has ended has no visitor any more.
            self.leaves.set()

    async def answered(self) -> _Visit:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await serve_app(self.scope, self.receive, self.send, app=_app())
        return self

    @property
    def status(self) -> int:
        return self.sent[0]["status"]

    @property
    def headers(self) -> list[tuple[bytes, bytes]]:
        return self.sent[0]["headers"]

    @property
    def body(self) -> bytes:
        return b"".join(message["body"] for message in self.sent[1:])

    @property
    def arrived(self) -> dict[str, Any]:
        """The request as the app read it, from its echo."""
        return json.loads(self.body)

    @property
    def ended(self) -> bool:
        return not self.sent[-1].get("more_body", True)


async def test_the_app_gets_the_method_the_path_as_sent_and_the_query(lane: _Lane) -> None:
    visit = await _Visit("/a%2Fb%20c?x=1&y=%20", method="PATCH").answered()
    assert (visit.status, visit.ended) == (200, True)
    assert (visit.arrived["method"], visit.arrived["target"]) == ("PATCH", "/a%2Fb%20c?x=1&y=%20")


async def test_the_app_gets_the_visitor_s_headers_but_those_of_the_connection(lane: _Lane) -> None:
    visit = await _Visit(
        "/",
        headers=(
            ("cookie", "a=1"),
            ("connection", "keep-alive, X-Hop"),
            ("x-hop", "1"),
            ("keep-alive", "timeout=5"),
            ("te", "trailers"),
            ("proxy-authorization", "Basic eA=="),
        ),
    ).answered()
    assert visit.arrived["headers"] == [
        ["host", "status.pages.example"],
        ["cookie", "a=1"],
        ["x-forwarded-for", "192.0.2.7"],
        ["x-forwarded-proto", "https"],
        ["x-forwarded-host", "status.pages.example"],
    ]


async def test_the_visitor_s_address_joins_the_forwarded_ones_and_the_scheme_and_host_are_the_door_s(
    lane: _Lane,
) -> None:
    visit = await _Visit(
        "/",
        headers=(
            ("x-forwarded-for", "198.51.100.1"),
            ("x-forwarded-for", "198.51.100.2"),
            ("x-forwarded-proto", "http"),
            ("x-forwarded-host", "elsewhere.example"),
        ),
    ).answered()
    assert visit.arrived["headers"][1:] == [
        ["x-forwarded-for", "198.51.100.1, 198.51.100.2, 192.0.2.7"],
        ["x-forwarded-proto", "https"],
        ["x-forwarded-host", "status.pages.example"],
    ]


@pytest.mark.parametrize("framing", [("content-length", "6"), ("transfer-encoding", "chunked")])
async def test_the_app_gets_the_body_whole(lane: _Lane, framing: tuple[str, str]) -> None:
    visit = await _Visit("/", method="PATCH", headers=(framing,), body=(b"one", b"two")).answered()
    assert visit.arrived["body"] == "onetwo"


async def test_the_visitor_gets_the_app_s_status_and_headers_but_those_of_the_connection(lane: _Lane) -> None:
    visit = await _Visit("/headers").answered()
    assert (visit.status, visit.body) == (404, b"none")
    assert [header for header in visit.headers if header[0] not in (b"date", b"server")] == [
        (b"set-cookie", b"a=1"),
        (b"set-cookie", b"b=2"),
        (b"content-length", b"4"),
    ]


async def test_the_answer_is_streamed_as_it_comes(lane: _Lane, server: _AppServer) -> None:
    visit = _Visit("/stream")
    answering = asyncio.create_task(visit.answered())
    await poll_until(lambda: visit.body == b"first")
    server.next_part.release()
    await poll_until(lambda: visit.body == b"firstsecond")
    assert not visit.ended
    server.next_part.release()
    await answering
    assert visit.ended


async def test_the_sandbox_is_touched_while_the_answer_streams_and_no_more_after(
    lane: _Lane, server: _AppServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    touched: list[str] = []

    async def touch(session_id: str) -> None:
        touched.append(session_id)

    assert app_door._TOUCH_SECONDS == 60
    monkeypatch.setattr(app_door, "_TOUCH_SECONDS", 0.01)
    monkeypatch.setattr(lane.sandbox, "touch_session", touch)
    visit = _Visit("/stream")
    answering = asyncio.create_task(visit.answered())
    await poll_until(lambda: len(touched) >= 2)
    server.next_part.release(2)
    await answering
    assert set(touched) == {lane.session.id}
    assert not [task for task in asyncio.all_tasks() if "_keep_in_use" in repr(task)]


async def test_an_upgrade_is_not_served_and_starts_nothing(lane: _Lane) -> None:
    visit = await _Visit("/", headers=(("connection", "Upgrade"), ("upgrade", "websocket"))).answered()
    assert visit.status == 501
    assert b"This address does not serve that request." in visit.body
    assert (lane.asked, lane.relays) == (0, [])


async def test_a_relay_that_ends_in_the_middle_of_the_answer_ends_it_unfinished(lane: _Lane) -> None:
    visit = _Visit("/stream")
    answering = asyncio.create_task(visit.answered())
    await poll_until(lambda: visit.body == b"first")
    await lane.relays[0].kill()
    with pytest.raises((httpcore.NetworkError, httpcore.ProtocolError)):
        await answering
    assert (visit.status, visit.body, visit.ended) == (200, b"first", False)


async def test_requests_side_by_side_have_a_relay_each_and_ten_are_kept(lane: _Lane) -> None:
    # The app answers none before all have reached it.
    visits = await asyncio.gather(*(_Visit("/together").answered() for _ in range(SIDE_BY_SIDE)))
    assert [visit.body for visit in visits] == [b"together"] * SIDE_BY_SIDE
    assert len(lane.relays) == SIDE_BY_SIDE
    assert len(lane.connections) == 10
    await _Visit("/").answered()
    assert len(lane.relays) == SIDE_BY_SIDE


async def test_a_connection_idle_past_a_minute_is_closed_at_the_next_request(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _Visit("/").answered()
    [kept] = lane.connections
    monkeypatch.setattr("httpcore._async.http11.time", SimpleNamespace(monotonic=lambda: time.monotonic() + 61))
    await _Visit("/").answered()
    assert kept.is_closed()
    assert len(lane.relays) == 2


async def test_a_kept_connection_whose_relay_ended_is_replaced(lane: _Lane) -> None:
    await _Visit("/").answered()
    [kept] = lane.connections
    await lane.relays[0].kill()
    await poll_until(kept.has_expired)
    assert (await _Visit("/").answered()).status == 200
    assert (len(lane.relays), lane.asked_again) == (2, 0)


async def test_a_closed_port_has_the_app_started_and_the_same_request_goes_on(lane: _Lane) -> None:
    open_port, lane.port = lane.port, 1

    async def listen() -> None:
        lane.port = open_port

    lane.start = listen
    visit = await _Visit("/", method="PATCH", headers=(("content-length", "6"),), body=(b"one", b"two")).answered()
    assert (visit.status, visit.arrived["body"], lane.asked_again) == (200, "onetwo", 1)


async def test_a_sandbox_that_sleeps_has_the_app_started(lane: _Lane) -> None:
    await _Visit("/").answered()
    [kept] = lane.connections
    await lane.sandbox.sleep_session(lane.session.id)
    await poll_until(kept.has_expired)

    async def wake() -> None:
        await lane.sandbox.create_session(SPEC)

    lane.start = wake
    visit = await _Visit("/").answered()
    assert (visit.status, lane.asked_again) == (200, 1)


async def test_a_port_still_closed_after_the_start_is_the_app_s_page_and_no_second_start(lane: _Lane) -> None:
    lane.port = 1
    visit = await _Visit("/").answered()
    assert (visit.status, lane.asked_again) == (502, 1)
    assert b"The app did not start" in visit.body


async def test_a_relay_the_sandbox_cannot_start_is_the_app_s_page_at_once(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_args: Any, **_kwargs: Any) -> None:
        raise SandboxError("no process can be started")

    monkeypatch.setattr(HostRunSession, "_exec_start", refused)
    visit = await _Visit("/").answered()
    assert (visit.status, lane.asked_again) == (502, 0)


async def test_an_app_that_ends_the_connection_without_an_answer_is_its_page_and_is_asked_once(
    lane: _Lane, server: _AppServer, caplog: pytest.LogCaptureFixture
) -> None:
    server.next_part.release()
    visit = await _Visit("/silent").answered()
    assert (visit.status, len(lane.relays), lane.asked_again) == (502, 1, 0)
    assert "the live app of status did not answer" in caplog.text


@pytest.mark.parametrize(
    ("refusal", "status", "heading"),
    [
        (AppDidNotStartError("it ended"), 502, b"The app did not start"),
        (AppUnavailableError("no sandbox"), 503, b"The app is unavailable"),
        (UnavailableError("the start was taken over"), 503, b"The app is unavailable"),
        (SandboxError("the ledger is away"), 503, b"The app is unavailable"),
    ],
)
async def test_an_app_that_cannot_be_brought_up_is_the_page_of_its_case(
    lane: _Lane, refusal: Exception, status: int, heading: bytes
) -> None:
    lane.refusal = refusal
    visit = await _Visit("/").answered()
    assert (visit.status, lane.relays) == (status, [])
    assert heading in visit.body


async def test_an_app_deleted_while_its_request_waited_is_nothing_here(lane: _Lane) -> None:
    lane.refusal = RecordOutOfReachError(PUBLICATION_KIND, "status")
    visit = await _Visit("/").answered()
    assert (visit.status, lane.relays) == (404, [])
    assert b"Nothing here" in visit.body


async def test_a_visitor_who_leaves_in_the_middle_of_the_answer_ends_its_relay(lane: _Lane) -> None:
    visit = _Visit("/stream")
    answering = asyncio.create_task(visit.answered())
    await poll_until(lambda: visit.body == b"first")
    visit.leaves.set()
    await answering
    assert (visit.ended, lane.connections) == (False, [])


async def test_a_visitor_who_leaves_before_the_app_answers_ends_its_relay(lane: _Lane, server: _AppServer) -> None:
    visit = _Visit("/silent")
    answering = asyncio.create_task(visit.answered())
    await poll_until(server.asked.is_set)
    visit.leaves.set()
    await answering
    assert (visit.sent, lane.connections) == ([], [])


async def test_a_visitor_who_leaves_in_the_middle_of_the_body_is_answered_nothing(lane: _Lane) -> None:
    visit = _Visit("/", method="PATCH", headers=(("content-length", "6"),), body=(b"one", b"two"))
    visit._unsent.pop()
    visit.leaves.set()
    await visit.answered()
    assert (visit.sent, lane.connections) == ([], [])


async def test_a_body_past_the_surface_s_bound_is_refused_by_the_surface(lane: _Lane) -> None:
    visit = _Visit("/", method="PATCH", headers=(("transfer-encoding", "chunked"),), body=(b"one", b"two"))

    async def door(scope: Any, receive: Any, send: Any) -> None:
        await serve_app(scope, receive, send, app=_app())

    await call_with_body_bound(
        door, visit.scope, visit.receive, visit.send, cap=4, refusal=lambda: visitor_page(not_served(413))
    )
    assert (visit.status, lane.connections) == (413, [])
