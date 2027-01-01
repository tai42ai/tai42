"""The shared HTTP client: api-key auth, the ``{data}``/``{error}`` envelope,
typed errors per status, and incremental SSE streaming — all against a fake
httpx transport, never a real network.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator

import httpx
import pytest

from tai42_cli.client import (
    ApiClient,
    ApiError,
    AuthError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    iter_sse_data,
)


def _client(handler) -> ApiClient:
    return ApiClient("http://tai.test", "secret-key", transport=httpx.MockTransport(handler))


def test_default_timeout_is_generous_read_and_snappy_connect() -> None:
    # A slow-but-succeeding fleet op (a config write blocks on the full worker-reload
    # broadcast) must not read-timeout, while a dead server still fails fast on connect.
    with ApiClient("http://tai.test", "secret-key") as client:
        timeout = client._client.timeout
    assert timeout.read == 120.0
    assert timeout.connect == 5.0
    assert timeout.write == 30.0
    assert timeout.pool == 30.0


def test_read_timeout_override_tunes_only_the_read_window() -> None:
    with ApiClient("http://tai.test", "secret-key", read_timeout=300.0) as client:
        timeout = client._client.timeout
    assert timeout.read == 300.0
    # Connect stays snappy regardless of the read override.
    assert timeout.connect == 5.0


def test_get_unwraps_data_and_sends_api_key() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["x-api-key"] = request.headers["x-api-key"]
        seen["path"] = request.url.path
        return httpx.Response(200, json={"data": ["a", "b"]})

    with _client(handler) as client:
        result = client.get("/api/tools")

    assert result == ["a", "b"]
    assert seen["x-api-key"] == "secret-key"
    assert seen["path"] == "/api/tools"


def test_post_sends_json_body_and_unwraps() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"name": "x"}
        return httpx.Response(200, json={"data": {"ok": True}})

    with _client(handler) as client:
        assert client.post("/api/tools", json={"name": "x"}) == {"ok": True}


def test_no_content_returns_none() -> None:
    with _client(lambda request: httpx.Response(204)) as client:
        assert client.delete("/api/keys/u") is None


@pytest.mark.parametrize(
    ("status", "error_cls"),
    [
        (401, AuthError),
        (404, NotFoundError),
        (409, ConflictError),
        (400, BadRequestError),
    ],
)
def test_error_status_raises_typed_error(status: int, error_cls: type[ApiError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "boom detail"})

    with _client(handler) as client, pytest.raises(error_cls) as excinfo:
        client.get("/api/tools")

    assert excinfo.value.status_code == status
    if status == 401:
        assert "not authenticated" in excinfo.value.message
    else:
        assert "boom detail" in excinfo.value.message


def test_unmapped_status_raises_base_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "kaboom"})

    with _client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.get("/api/tools")

    assert type(excinfo.value) is ApiError
    assert excinfo.value.status_code == 500
    assert "kaboom" in excinfo.value.message


def test_malformed_success_envelope_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": 1})

    with _client(handler) as client, pytest.raises(ApiError, match="malformed success envelope"):
        client.get("/api/tools")


def test_non_json_success_body_raises_malformed_envelope() -> None:
    # A 2xx whose body is not JSON (a proxy's HTML page) must surface as the typed
    # ApiError, not a raw json.JSONDecodeError traceback.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>proxy interstitial</html>")

    with _client(handler) as client, pytest.raises(ApiError, match="malformed success envelope"):
        client.get("/api/tools")


def test_request_raw_returns_body_without_unwrapping() -> None:
    # A download route answers outside the ``{"data": ...}`` envelope; request_raw
    # returns the raw response carrying the auth header, unwrapping nothing.
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["x-api-key"] = request.headers["x-api-key"]
        return httpx.Response(200, text="id,name\n1,alpha\n")

    with _client(handler) as client:
        response = client.request_raw("GET", "/api/obs/export")

    assert response.text == "id,name\n1,alpha\n"
    assert seen["x-api-key"] == "secret-key"


def test_request_raw_raises_typed_error_on_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "no such export"})

    with _client(handler) as client, pytest.raises(NotFoundError, match="no such export"):
        client.request_raw("GET", "/api/obs/export")


class _BodyReadingTransport(httpx.BaseTransport):
    """Pulls the request body chunk by chunk, as a network transport does, then answers."""

    def __init__(self, response: httpx.Response, log: list[str]) -> None:
        self._response = response
        self._log = log
        self.headers = httpx.Headers()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.headers = request.headers
        assert isinstance(request.stream, httpx.SyncByteStream)
        for chunk in request.stream:
            self._log.append(f"sent {chunk.decode()}")
        return self._response


def test_request_raw_sends_an_iterated_body_chunk_by_chunk() -> None:
    log: list[str] = []

    def body() -> Iterator[bytes]:
        for chunk in ("a", "b"):
            log.append(f"read {chunk}")
            yield chunk.encode()

    transport = _BodyReadingTransport(httpx.Response(200, json={"data": {}}), log)
    with ApiClient("http://tai.test", "secret-key", transport=transport) as client:
        client.request_raw("PUT", "/api/files/x", content=body(), headers={"Content-Type": "application/x-tar"})

    assert log == ["read a", "sent a", "read b", "sent b"]
    assert transport.headers["transfer-encoding"] == "chunked"
    assert transport.headers["content-type"] == "application/x-tar"
    assert transport.headers["x-api-key"] == "secret-key"


def test_request_raw_sends_a_form_with_its_fields_then_a_part_per_file() -> None:
    log: list[str] = []
    transport = _BodyReadingTransport(httpx.Response(200, json={"data": {}}), log)
    files = [("file", ("a.txt", b"one")), ("file", ("below/b.txt", io.BytesIO(b"two")))]
    with ApiClient("http://tai.test", "secret-key", transport=transport) as client:
        client.request_raw("POST", "/api/files", files=files, fields={"live": "false"})

    sent = "".join(entry.removeprefix("sent ") for entry in log)
    named = [line for line in sent.split("\r\n") if line.startswith("Content-Disposition")]
    assert named == [
        'Content-Disposition: form-data; name="live"',
        'Content-Disposition: form-data; name="file"; filename="a.txt"',
        'Content-Disposition: form-data; name="file"; filename="below/b.txt"',
    ]
    assert transport.headers["content-type"].startswith("multipart/form-data; boundary=")


def test_request_raw_raises_the_typed_error_on_a_refused_iterated_body() -> None:
    transport = _BodyReadingTransport(httpx.Response(413, json={"error": "over the bound"}), [])
    with (
        ApiClient("http://tai.test", "secret-key", transport=transport) as client,
        pytest.raises(ApiError, match="over the bound") as excinfo,
    ):
        client.request_raw("PUT", "/api/files/x", content=iter([b"a"]))

    assert excinfo.value.status_code == 413


def test_request_raw_lets_the_iterated_body_s_own_error_out() -> None:
    def body() -> Iterator[bytes]:
        yield b"a"
        raise PermissionError("cannot read b.md")

    transport = _BodyReadingTransport(httpx.Response(200), [])
    with (
        ApiClient("http://tai.test", "secret-key", transport=transport) as client,
        pytest.raises(PermissionError, match=r"cannot read b\.md"),
    ):
        client.request_raw("PUT", "/api/files/x", content=body())


def test_error_with_failed_members_names_each_member_after_the_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        fields = [{"loc": ["location", "lable"], "type": "extra_forbidden"}, {"loc": ["message"], "type": "missing"}]
        return httpx.Response(422, json={"error": "invalid request body", "fields": fields})

    with _client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.post("/api/notify", json={})

    assert excinfo.value.message == "invalid request body: location.lable (extra_forbidden); message (missing)"


def test_error_without_envelope_falls_back_to_body_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="plain not found")

    with _client(handler) as client, pytest.raises(NotFoundError, match="plain not found"):
        client.get("/api/tools")


class _RecordingStream(httpx.SyncByteStream):
    """A byte stream that logs each chunk as it is pulled, so a test can prove
    the client consumes frames incrementally rather than buffering the run."""

    def __init__(self, chunks: list[bytes], log: list[tuple[str, str]]) -> None:
        self._chunks = chunks
        self._log = log

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._chunks:
            self._log.append(("emit", chunk.decode()))
            yield chunk

    def close(self) -> None:  # pragma: no cover - no resources to release
        pass


def test_stream_yields_sse_frames_incrementally() -> None:
    log: list[tuple[str, str]] = []
    frames = [b'data: {"type": "a"}\n\n', b": keepalive\n\n", b'data: {"type": "b"}\n\n']

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept"] == "text/event-stream"
        return httpx.Response(200, stream=_RecordingStream(frames, log))

    with _client(handler) as client:
        for event, data, frame_id in client.stream("POST", "/api/agents/x/runs", json={}):
            # Neither an ``event:`` nor an ``id:`` line arrives, so both surface as None.
            assert event is None
            assert frame_id is None
            log.append(("frame", data))

    # Only the two data frames surface; the keepalive comment is dropped.
    yielded = [value for kind, value in log if kind == "frame"]
    assert yielded == ['{"type": "a"}', '{"type": "b"}']
    # The first frame is yielded before the last chunk is emitted — incremental,
    # not buffered.
    assert log.index(("frame", '{"type": "a"}')) < log.index(("emit", frames[-1].decode()))


def test_stream_surfaces_the_frame_s_event_type_and_id() -> None:
    # The type rides on an ``event:`` line and the cursor on an ``id:`` line, beside the
    # payload's ``data:``; the parser must surface both.
    body = b'id: 7-0\nevent: interaction.answered\ndata: {"interaction_id": "i1"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    with _client(handler) as client:
        frames = list(client.stream("GET", "/api/interactions/stream"))

    assert frames == [("interaction.answered", '{"interaction_id": "i1"}', "7-0")]


def test_iter_sse_data_reads_each_frame_s_own_event_and_id() -> None:
    lines = [
        "id: 12",
        "event: interaction.removed",
        'data: {"interaction_id": "i2"}',
        "",
        'data: {"type": "agent.step"}',
        "",
    ]

    assert list(iter_sse_data(iter(lines))) == [
        ("interaction.removed", '{"interaction_id": "i2"}', "12"),
        (None, '{"type": "agent.step"}', None),
    ]


def test_iter_sse_data_yields_no_frame_the_stream_ends_inside() -> None:
    lines = ["id: 1", "event: a", "data: {}", "", "id: 2", "event: b", 'data: {"cut']

    assert list(iter_sse_data(iter(lines))) == [("a", "{}", "1")]


def test_stream_raises_typed_error_before_any_frame() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "nope"})

    with _client(handler) as client, pytest.raises(AuthError):
        list(client.stream("POST", "/api/agents/x/runs", json={}))


def test_open_raw_gives_the_headers_then_the_body_in_chunks_as_they_arrive() -> None:
    log: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept"] == "application/x-tar"
        assert request.headers["x-api-key"] == "secret-key"
        assert request.url.params["depth"] == "1"
        return httpx.Response(
            200, headers={"content-type": "application/x-tar"}, stream=_RecordingStream([b"one", b"two"], log)
        )

    with (
        _client(handler) as client,
        client.open_raw("GET", "/api/files/x", params={"depth": "1"}, headers={"Accept": "application/x-tar"}) as raw,
    ):
        assert raw.headers["content-type"] == "application/x-tar"
        assert log == []
        for chunk in raw.iter_bytes():
            log.append(("read", chunk.decode()))

    assert log == [("emit", "one"), ("read", "one"), ("emit", "two"), ("read", "two")]


def test_open_raw_raises_the_typed_error_on_entry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, stream=_RecordingStream([b'{"error": ', b'"no such file"}'], []))

    with (
        _client(handler) as client,
        pytest.raises(NotFoundError, match="no such file"),
        client.open_raw("GET", "/api/files/x"),
    ):
        pytest.fail("a failure status must not open")


def test_open_raw_lets_a_drop_while_the_body_is_read_out() -> None:
    def dropped() -> Iterator[bytes]:
        yield b"one"
        raise httpx.ReadError("connection dropped")

    with (
        _client(lambda request: httpx.Response(200, content=dropped())) as client,
        client.open_raw("GET", "/api/files/x") as raw,
    ):
        chunks = raw.iter_bytes()
        assert next(chunks) == b"one"
        with pytest.raises(httpx.ReadError, match="connection dropped"):
            next(chunks)


def test_error_with_an_outcome_carries_the_outcome_after_the_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "tool run failed", "outcome": {"reason": "no café", "step": 2}})

    with _client(handler) as client, pytest.raises(ApiError) as excinfo:
        client.post("/api/run-tool", json={})

    assert excinfo.value.message == 'tool run failed: {"reason": "no café", "step": 2}'


def _redirect(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(308, headers={"location": "https://tai.test/"})


def test_a_redirected_delete_is_an_error_naming_its_status() -> None:
    with _client(_redirect) as client, pytest.raises(ApiError, match="HTTP 308") as excinfo:
        client.delete("/api/agents/x")

    assert excinfo.value.status_code == 308


def test_a_redirected_download_is_an_error_naming_its_status() -> None:
    with _client(_redirect) as client:
        with pytest.raises(ApiError, match="HTTP 308"):
            client.request_raw("GET", "/api/storage/x")
        with pytest.raises(ApiError, match="HTTP 308"), client.open_raw("GET", "/api/files/x"):
            pytest.fail("a redirect must not open")


@pytest.mark.parametrize("size", [1, 2, 3, 1000])
def test_stream_cuts_lines_at_line_feeds_and_carriage_returns_only(size: int) -> None:
    text = "a\u2028b\u2029c\x85d\x0be\x0cf\x1cg"
    body = f"id: 1\r\ndata: {text}\r\n\r\nid: 2\rdata: {text}\r\rid: 3\ndata: {text}\n\n".encode()
    chunks = [body[start : start + size] for start in range(0, len(body), size)]

    with _client(lambda _request: httpx.Response(200, content=iter(chunks))) as client:
        frames = list(client.stream("GET", "/api/interactions/stream"))

    assert frames == [(None, text, "1"), (None, text, "2"), (None, text, "3")]
