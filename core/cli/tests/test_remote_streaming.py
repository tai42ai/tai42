"""Streaming remote commands render SSE frames incrementally, never buffered.

The interactions stream door is an SSE stream; its command must print each frame
as it arrives. Incrementality is proven with a stream that emits frames
and then FAILS mid-stream: a buffering client would surface nothing, so seeing the
earlier frames in the output proves they reached stdout before the stream ended.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import run_cli


def test_stream_is_incremental_not_buffered(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_body():
        yield b'data: {"type": "interaction.added", "n": 1}\n\n'
        yield b'data: {"type": "interaction.added", "n": 2}\n\n'
        raise httpx.ReadError("connection dropped mid-stream")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/interactions/stream"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=failing_body())

    result = run_cli(monkeypatch, handler, ["interactions", "stream"])
    # The stream failed mid-way, but the frames emitted before the failure must
    # already be in the output — proof the frames were rendered as they arrived,
    # not held until the whole stream completed.
    assert '"n": 1' in result.output
    assert '"n": 2' in result.output


def test_interactions_list_gets_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``list`` reads ONE page from the paged GET door (not the stream); the page window
    # options ride the query string and the page prints.
    page = {
        "items": [{"interaction_id": "i1", "question": "one?"}],
        "total": 1,
        "page_size": 25,
        "next_cursor": None,
        "truncated": False,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/interactions"
        assert request.url.params.get("cursor") == "Y3Vyc29y"
        assert request.url.params.get("page_size") == "25"
        return httpx.Response(200, json={"data": page})

    result = run_cli(monkeypatch, handler, ["interactions", "list", "--cursor", "Y3Vyc29y", "--page-size", "25"])
    assert result.exit_code == 0, result.output
    assert "i1" in result.output


def _typed_sse_body(frames: list[tuple[str, dict]]) -> bytes:
    """An SSE body whose frames carry their type on an out-of-band ``event:`` line,
    as the interactions stream frames them."""
    return "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in frames).encode()


def test_interactions_stream_distinguishes_event_types(monkeypatch: pytest.MonkeyPatch) -> None:
    # An answered and a removed interaction carry byte-identical data; only the
    # out-of-band event type tells them apart, so it must reach the printed output.
    payload = {"interaction_id": "i1", "group_id": "g1"}
    body = _typed_sse_body([("interaction.answered", payload), ("interaction.removed", payload)])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/interactions/stream"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    result = run_cli(monkeypatch, handler, ["interactions", "stream"])
    assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 2
    answered, removed = json.loads(lines[0]), json.loads(lines[1])
    assert answered["event"] == "interaction.answered"
    assert removed["event"] == "interaction.removed"
    # The discriminator is what distinguishes them — the data alone is identical.
    assert answered["data"] == removed["data"] == payload


def test_a_frame_prints_as_one_json_line_led_by_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # The third frame has neither an id nor a type, the fourth a payload that is not JSON.
    body = (
        b'id: 5-0\nevent: add\ndata: {"n": 1}\n\n'
        b'event: add\ndata: {"n": 2}\n\n'
        b'data: {"n": 3}\n\n'
        b"id: 6-0\nevent: add\ndata: plain\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    result = run_cli(monkeypatch, handler, ["interactions", "stream"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        '{"id": "5-0", "event": "add", "data": {"n": 1}}',
        '{"event": "add", "data": {"n": 2}}',
        '{"event": null, "data": {"n": 3}}',
        '{"id": "6-0", "event": "add", "data": "plain"}',
    ]


def test_framed_event_control_chars_are_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    # A terminal escape smuggled into a typed frame must still be stripped, and the
    # event type must survive so the frame stays attributable.
    body = 'event: interaction.answered\ndata: {"interaction_id": "i\x1b[31m1\x07"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    result = run_cli(monkeypatch, handler, ["interactions", "stream"])
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output  # the ESC that arms an ANSI sequence is gone
    assert "\x07" not in result.output  # BEL is gone
    assert "interaction.answered" in result.output  # the event type still identifies the frame


def test_interactions_answer_posts_json_value(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/interactions/i1/answer"
        assert json.loads(request.content) == {"answer": "yes"}
        return httpx.Response(200, json={"data": {"interaction_id": "i1", "status": "answered"}})

    result = run_cli(monkeypatch, handler, ["interactions", "answer", "i1", "--answer", '"yes"'])
    assert result.exit_code == 0, result.output
    assert "answered" in result.output
