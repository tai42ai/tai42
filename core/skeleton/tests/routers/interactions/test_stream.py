"""Interactions tail-only SSE stream: live tail, keepalive cadence, SSE resume, and
audience-isolation stream filtering."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import cast

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse
from tai42_contract.interactions import AnswerFormat, InteractionResponse

from tai42_skeleton.operations.interactions import pending_frame
from tai42_skeleton.routers import interactions as router
from tai42_skeleton.routers.interactions.stream import _CONNECT_FRAME, _stream_events

from ..._http_responses import response_json
from ..._interaction_doors import stream_module
from ._harness import (
    _EXPECTED_MEDIA_FRAME,
    _MEDIA_ITEMS,
    _add_ids,
    _AliveRequest,
    _caller_ask_request,
    _collect_stream,
    _event_ids,
    _events_cursor,
    _external_request,
    _frame_fields,
    _identity,
    _is_event,
    _media_request,
    _plain_request,
    _seed,
    _seed_addressed,
    _sensitive_request,
    _stream_request,
    _tail_add_frames,
    _tail_collect,
    make_request,
)


async def test_stream_tail_hides_caller_ask_add(wired):
    # A caller ask is addressed to the calling run and never appears on the user-facing
    # inbox tail: its add frame is suppressed while a co-added user ask still forwards.
    async def _inject():
        await wired.store.add(wired.fake, _caller_ask_request(wired.store, iid="cA", gid="cgA"), idle_ttl=86400)
        await _seed(wired, iid="uB", gid="ugB")

    frames = await _tail_collect(wired, _inject)
    assert _add_ids(frames) == ["uB"]


async def test_stream_route_returns_streaming_response(wired):
    from starlette.responses import StreamingResponse

    resp = await router.stream(make_request("GET"))
    assert isinstance(resp, StreamingResponse)


async def test_stream_cursor_captured_before_response_delivers_later_add(wired):
    # The route handler captures the tail cursor BEFORE returning the response, so an add
    # published after the handler returns — but before the generator's first XREAD — has
    # an id past the cursor and is still delivered. This is the post-headers guarantee: a
    # client holding the response headers never misses a later add.
    from starlette.responses import StreamingResponse

    resp = await router.stream(cast(Request, _AliveRequest(alive=1)))
    assert isinstance(resp, StreamingResponse)
    await _seed(wired, iid="late1", gid="glate")  # published AFTER stream() returned
    frames = [cast(str, frame) async for frame in resp.body_iterator]
    assert _add_ids(frames) == ["late1"]


async def test_stream_flushes_connect_comment_before_tail(wired):
    # The FIRST body byte is a no-op SSE comment flushed at connect — BEFORE the tail's
    # first (blocking) XREAD and therefore before any keepalive interval. This is what lets
    # a fetch-reader client whose Fetch resolves a streamed response only on the first body
    # byte (Firefox; Chromium resolves on the headers) treat the stream as connected in
    # ~0.1s and run its connect-time base refetch now, instead of a full keepalive interval
    # (default 15s) later — the inbox would otherwise be up to 15s stale on every connect.
    # Pulling ONE frame must resolve WITHOUT any XREAD (proving it precedes the tail loop).
    cursor = await _events_cursor(wired)
    xread_calls = {"n": 0}
    real_xread = wired.fake.xread

    async def _counting_xread(streams, block=None):
        xread_calls["n"] += 1
        return await real_xread(streams, block=block)

    wired.monkeypatch.setattr(wired.fake, "xread", _counting_xread)
    gen = _stream_events(cast(Request, _AliveRequest(alive=1)), wired.store, cursor)
    try:
        first = await gen.__anext__()
    finally:
        await gen.aclose()
    assert first == _CONNECT_FRAME
    assert first.startswith(":"), "the connect frame must be an ignorable SSE comment"
    assert xread_calls["n"] == 0, "the connect frame must flush before the tail's first XREAD"


async def test_stream_tail_add_carries_sensitive_flag(wired):
    # The live tail re-fetches the state and forwards the add frame; the sensitive
    # flag must ride that frame too (the question is added after cursor capture).
    async def _inject():
        await wired.store.add(wired.fake, _sensitive_request(wired.store, iid="s7", gid="sg7"), idle_ttl=86400)

    frames = await _tail_collect(wired, _inject)
    add_frames = [f for f in frames if _is_event(f, "interaction.add")]
    assert add_frames, frames
    payload = json.loads(_frame_fields(add_frames[-1])["data"])
    assert payload["interaction_id"] == "s7"
    assert payload["sensitive"] is True


async def test_stream_tail_forwards_add(wired):
    # A pending interaction whose add-event lands after cursor capture is
    # re-fetched and forwarded by the tail.
    async def _inject():
        await _seed(wired, iid="i5", gid="g5")

    frames = await _tail_collect(wired, _inject)
    assert any(_is_event(f, "interaction.add") for f in frames)


async def test_stream_tail_goes_on_past_an_add_whose_question_cannot_be_read(wired, caplog):
    async def _inject():
        await _seed(wired, iid="bad", gid="g5")
        await wired.fake.hset(wired.store.state_key("bad"), "request", json.dumps({"no_such_field": 1}))
        await _seed(wired, iid="good", gid="g5")

    frames = await _tail_collect(wired, _inject)
    [add] = [f for f in frames if _is_event(f, "interaction.add")]
    assert json.loads(_frame_fields(add)["data"])["interaction_id"] == "good"
    assert "bad" in caplog.text


async def test_stream_tail_add_carries_media(wired):
    # The live tail re-fetches the pending state and forwards the media on the add frame.
    payloads = await _tail_add_frames(wired, _media_request(wired.store, iid="m7", gid="mg7", media=_MEDIA_ITEMS))
    assert payloads, "no add frame forwarded by the tail"
    assert payloads[-1]["interaction_id"] == "m7"
    assert payloads[-1]["media"] == _EXPECTED_MEDIA_FRAME


async def test_stream_tail_keepalive_then_disconnect(wired):
    # An idle tail whose keepalive deadline is due emits the SSE keepalive comment,
    # and a client disconnect ends the generator instead of blocking forever. A
    # zero window makes the deadline due on the first idle iteration.
    wired.monkeypatch.setattr(stream_module, "_KEEPALIVE_SECONDS", 0)
    cursor = await _events_cursor(wired)
    frames = await _collect_stream(_stream_events(_stream_request(), wired.store, cursor))
    # The connect comment flushes first (at connect, before the tail's first XREAD), then
    # the idle window's due keepalive.
    assert frames == [_CONNECT_FRAME, ": keepalive\n\n"]


async def test_keepalive_is_deadline_driven_not_reset_by_filtered_events(wired):
    # A restricted caller's keepalive cadence is independent of other identities'
    # volume, and the keepalive is DEADLINE-driven — not emitted once per window that
    # yields nothing to this caller. Two clock-controlled tail windows, no real waits:
    #   window 1: a bob-addressed add the alice caller filters out lands BEFORE the
    #             armed deadline (clock 1000 -> 1003, deadline 1010). No keepalive may
    #             fire — a per-non-yielding-window keepalive here would leak other
    #             identities' activity timing.
    #   window 2: an idle window crosses the deadline (clock 1003 -> 1011 >= 1010).
    #             EXACTLY ONE keepalive fires — and only because the filtered window
    #             left the 1010 deadline untouched (a reset to 1013 would suppress it).
    # Asserting on the full frame list makes any spurious keepalive visible.
    clock = {"t": 1000.0}
    wired.monkeypatch.setattr(stream_module, "_now", lambda: clock["t"])
    wired.monkeypatch.setattr(stream_module, "_KEEPALIVE_SECONDS", 10)

    real_xread = wired.fake.xread
    advances = iter([3, 8])  # window 1 stays before the deadline; window 2 crosses it
    injected = {"done": False}

    async def _advancing_xread(streams, block=None):
        # A bob-addressed add lands live on the first window (cursor captured an empty
        # tail): window 1's XREAD returns a NON-empty result the restricted alice caller
        # filters out entirely.
        if not injected["done"]:
            injected["done"] = True
            await _seed_addressed(wired, "b1", "gb", "bob")
        result = await real_xread(streams, block=block)
        clock["t"] += next(advances, 0)  # model time elapsed while blocked in this window
        return result

    wired.monkeypatch.setattr(wired.fake, "xread", _advancing_xread)

    with _identity(user_id="keyA", owner="alice"):
        # The tail arms the deadline at _now() + 10 == 1010.
        gen = _stream_events(cast(Request, _AliveRequest(alive=2)), wired.store, "0-0")
        tail = [frame async for frame in gen]
    # The filtered window emitted nothing and left the deadline at 1010; only window 2's
    # deadline crossing emits a keepalive. A dropped `_now() >= next_keepalive` guard
    # would instead fire a keepalive every non-yielding window, doubling the count. The
    # connect comment flushes first, before either tail window.
    assert tail == [_CONNECT_FRAME, ": keepalive\n\n"]


async def test_keepalive_deadline_rearmed_by_delivered_frame(wired):
    # A frame delivered to THIS caller re-arms the keepalive deadline, so an idle
    # window that follows soon after does NOT emit a keepalive. Two clock-controlled
    # tail windows, no real waits:
    #   window 1: a keyA-addressed (entitled) add lands BEFORE the armed deadline
    #             (clock 1000 -> 1008, deadline 1010). Delivering it re-arms the
    #             deadline to _now() + 10 == 1018.
    #   window 2: an idle window advances past the ORIGINAL deadline but not the
    #             re-armed one (clock 1008 -> 1012; 1010 < 1012 < 1018). No keepalive
    #             may fire — were the delivered frame not to re-arm the deadline, this
    #             window would spuriously emit one.
    # Asserting on the full frame list makes any spurious keepalive visible.
    clock = {"t": 1000.0}
    wired.monkeypatch.setattr(stream_module, "_now", lambda: clock["t"])
    wired.monkeypatch.setattr(stream_module, "_KEEPALIVE_SECONDS", 10)

    real_xread = wired.fake.xread
    advances = iter([8, 4])  # window 1 stays before the deadline; window 2 crosses only the original
    injected = {"done": False}

    async def _advancing_xread(streams, block=None):
        # A keyA-addressed add lands live on the first window (cursor captured an empty
        # tail): window 1's XREAD returns it and the entitled keyA caller delivers it.
        if not injected["done"]:
            injected["done"] = True
            await _seed_addressed(wired, "a1", "ga", "alice", key="keyA")
        result = await real_xread(streams, block=block)
        clock["t"] += next(advances, 0)  # model time elapsed while blocked in this window
        return result

    wired.monkeypatch.setattr(wired.fake, "xread", _advancing_xread)

    with _identity(user_id="keyA", owner="alice"):
        # The tail arms the deadline at _now() + 10 == 1010.
        gen = _stream_events(cast(Request, _AliveRequest(alive=2)), wired.store, "0-0")
        tail = [frame async for frame in gen]
    # Only the entitled add rides the tail (after the leading connect comment); the
    # following idle window stays silent because delivering the add re-armed the deadline
    # to 1018. Dropping the `if yielded` reset would leave the deadline at 1010 and emit a
    # spurious keepalive.
    assert tail[0] == _CONNECT_FRAME
    assert len(tail) == 2, tail
    assert _add_ids(tail) == ["a1"]
    assert ": keepalive\n\n" not in tail


async def test_stream_tail_forwards_answered_and_removed(wired):
    # Events landing AFTER the cursor is captured (empty-at-capture -> "0-0") are
    # delivered by the tail: answered + removed frames both forward.
    async def _inject():
        wired.fake._xadd(
            wired.store.events_key, {"type": "interaction.answered", "interaction_id": "i9", "group_id": "g9"}
        )
        wired.fake._xadd(
            wired.store.events_key, {"type": "interaction.removed", "interaction_id": "i9", "group_id": "g9"}
        )

    frames = await _tail_collect(wired, _inject)
    assert any(_is_event(f, "interaction.answered") for f in frames)
    assert any(_is_event(f, "interaction.removed") for f in frames)


async def test_stream_tail_skips_malformed_event_without_crashing(wired):
    # A stream entry missing a required field (partial XADD / older-or-newer schema
    # / seeded frame) must be SKIPPED, not tear down the whole SSE tail: a valid
    # event queued behind it is still delivered.
    async def _inject():
        # A malformed frame (missing group_id) followed by a well-formed answered frame.
        wired.fake._xadd(wired.store.events_key, {"type": "interaction.answered", "interaction_id": "bad"})
        wired.fake._xadd(
            wired.store.events_key, {"type": "interaction.answered", "interaction_id": "i9", "group_id": "g9"}
        )

    frames = await _tail_collect(wired, _inject)
    answered = [f for f in frames if _is_event(f, "interaction.answered")]
    # The malformed entry was skipped; only the well-formed one surfaced.
    assert len(answered) == 1
    assert json.loads(_frame_fields(answered[0])["data"])["interaction_id"] == "i9"


async def test_stream_frames_carry_the_stream_id(wired):
    # Every event frame leads with an ``id:`` = the Redis stream message-id — the
    # resume token a reconnecting client echoes back as Last-Event-ID.
    async def _inject():
        await _seed(wired, iid="i1", gid="g1")

    frames = await _tail_collect(wired, _inject)
    add_frames = [f for f in frames if _is_event(f, "interaction.add")]
    assert add_frames, frames
    stream_id = _frame_fields(add_frames[0]).get("id")
    assert stream_id, add_frames[0]
    # It is the actual Redis message-id (a ``<ms>-<seq>`` token), not a placeholder.
    ms, _, seq = stream_id.partition("-")
    assert ms.isdigit(), stream_id
    assert seq.isdigit(), stream_id


async def test_stream_resume_delivers_gap_answered_frame(wired):
    # Composed path (the live report): a card goes pending, the client saw the add
    # frame's id, the connection drops, an ``answered`` event is XADDed WHILE the
    # client is disconnected, then the client reconnects sending that id as
    # Last-Event-ID. The resumed tail resumes AFTER the id and DELIVERS the gap
    # ``answered`` frame, so the card converges to answered instead of vanishing.
    from starlette.responses import StreamingResponse

    await _seed(wired, iid="i1", gid="g1")  # the add event -> the client's last-seen id
    last_seen = await _events_cursor(wired)
    # The answer lands during the disconnect gap.
    prior = InteractionResponse(
        interaction_id="i1", answer={}, answered_by="system:external-callback", answered_at=datetime.now(UTC)
    )
    await wired.store.record_answer(wired.fake, prior, "g1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)
    # Reconnect carrying the last-seen id as Last-Event-ID.
    resp = await router.stream(cast(Request, _AliveRequest(alive=1, headers={"last-event-id": last_seen})))
    assert isinstance(resp, StreamingResponse)
    frames = [cast(str, f) async for f in resp.body_iterator]
    answered = [f for f in frames if _is_event(f, "interaction.answered")]
    assert answered, frames
    assert json.loads(_frame_fields(answered[0])["data"])["interaction_id"] == "i1"
    # The resumed frame still carries its own id (so the next reconnect resumes past it).
    assert _frame_fields(answered[0]).get("id")


async def _seed_add_and_gap_answer(wired) -> None:
    await _seed(wired, iid="i1", gid="g1")
    prior = InteractionResponse(
        interaction_id="i1", answer={}, answered_by="system:external-callback", answered_at=datetime.now(UTC)
    )
    await wired.store.record_answer(wired.fake, prior, "g1", reply_ttl=60, ticket="TKT", ticket_ttl=86400)


def _refusal(resp) -> tuple[int, dict]:
    assert isinstance(resp, JSONResponse), type(resp)
    return resp.status_code, response_json(resp)


async def test_stream_resume_refuses_a_trimmed_last_event_id_with_410(wired, caplog):
    # A Last-Event-ID older than the smallest retained id cannot be replayed: the route
    # refuses before any body with 410 and the expired code, and logs nothing.
    await _seed_add_and_gap_answer(wired)
    with caplog.at_level(logging.DEBUG, logger="tai42_skeleton.routers.interactions"):
        resp = await router.stream(cast(Request, _AliveRequest(alive=1, headers={"last-event-id": "0-1"})))
    status, body = _refusal(resp)
    assert status == 410
    assert body["code"] == "interactions-resume-expired"
    assert "'0-1'" in body["error"]
    assert not caplog.records, [r.getMessage() for r in caplog.records]


async def test_stream_resume_refuses_a_malformed_last_event_id_with_400(wired, caplog):
    await _seed_add_and_gap_answer(wired)
    with caplog.at_level(logging.DEBUG, logger="tai42_skeleton.routers.interactions"):
        resp = await router.stream(cast(Request, _AliveRequest(alive=1, headers={"last-event-id": "not-an-id"})))
    status, body = _refusal(resp)
    assert status == 400
    assert body["code"] == "interactions-resume-malformed"
    assert "'not-an-id'" in body["error"]
    assert not caplog.records, [r.getMessage() for r in caplog.records]


async def test_stream_resume_refuses_any_last_event_id_against_an_empty_stream_with_410(wired):
    resp = await router.stream(cast(Request, _AliveRequest(alive=1, headers={"last-event-id": "1-0"})))
    status, body = _refusal(resp)
    assert status == 410
    assert body["code"] == "interactions-resume-expired"


async def test_stream_resume_query_param_gets_the_same_refusals(wired):
    await _seed_add_and_gap_answer(wired)
    expired = await router.stream(cast(Request, _AliveRequest(alive=1, query_params={"last_event_id": "0-1"})))
    malformed = await router.stream(cast(Request, _AliveRequest(alive=1, query_params={"last_event_id": "not-an-id"})))
    assert _refusal(expired)[0] == 410
    assert _refusal(malformed)[0] == 400


_NOT_STREAM_IDS = (
    "1_0-0",
    "+5-0",
    " 7-0",
    "7-0 ",
    "5--1",
    "5-+1",
    "\u0661-0",
    "99999999999999999999-0",
    "1-18446744073709551616",
)


@pytest.mark.parametrize("value", _NOT_STREAM_IDS)
@pytest.mark.parametrize("door", ["header", "query"])
async def test_stream_resume_refuses_a_value_that_is_not_a_stream_id_with_400(wired, value, door):
    # Only ``<ms>`` or ``<ms>-<seq>`` in ASCII digits, each part an unsigned 64-bit
    # integer, is a stream id; anything else is refused before any body.
    await _seed_add_and_gap_answer(wired)
    request = (
        _AliveRequest(alive=1, headers={"last-event-id": value})
        if door == "header"
        else _AliveRequest(alive=1, query_params={"last_event_id": value})
    )
    status, body = _refusal(await router.stream(cast(Request, request)))
    assert (status, body["code"]) == (400, "interactions-resume-malformed")


async def test_stream_resume_accepts_the_largest_stream_id(wired):
    from starlette.responses import StreamingResponse

    await _seed_add_and_gap_answer(wired)
    top = 2**64 - 1
    resp = await router.stream(cast(Request, _AliveRequest(alive=1, headers={"last-event-id": f"{top}-{top}"})))
    assert isinstance(resp, StreamingResponse)


async def test_stream_empty_last_event_id_is_a_fresh_connect_from_the_tail(wired):
    # An empty header is no resume: the stream opens at the tail end, so the event
    # already in the stream is not replayed and a later one is delivered.
    from starlette.responses import StreamingResponse

    await _seed(wired, iid="old", gid="gold")
    resp = await router.stream(cast(Request, _AliveRequest(alive=1, headers={"last-event-id": ""})))
    assert isinstance(resp, StreamingResponse)
    assert resp.status_code == 200
    await _seed(wired, iid="new", gid="gnew")
    frames = [cast(str, f) async for f in resp.body_iterator]
    assert _add_ids(frames) == ["new"]


async def test_restricted_stream_terminal_gated_by_the_event_s_address(wired):
    # A terminal frame is gated DIRECTLY on the address the store stamps into the event
    # payload: a restricted key sees a terminal ONLY of an ask whose ``key`` it is; a sibling
    # key's, the owner account's own and an unaddressed one are suppressed.
    async def _inject():
        ev = wired.store.events_key
        wired.fake._xadd(
            ev,
            {
                "type": "interaction.answered",
                "interaction_id": "mine",
                "group_id": "gm",
                "audience": "alice",
                "audience_kind": "human",
                "key": "keyA",
            },
        )
        wired.fake._xadd(
            ev,
            {
                "type": "interaction.answered",
                "interaction_id": "sibling",
                "group_id": "gs",
                "audience": "alice",
                "audience_kind": "human",
                "key": "keyB",
            },
        )
        wired.fake._xadd(
            ev,
            {
                "type": "interaction.answered",
                "interaction_id": "owner",
                "group_id": "go",
                "audience": "alice",
                "audience_kind": "human",
            },
        )
        wired.fake._xadd(ev, {"type": "interaction.removed", "interaction_id": "cast", "group_id": "gc"})  # unaddressed
        wired.fake._xadd(
            ev,
            {
                "type": "interaction.removed",
                "interaction_id": "mine2",
                "group_id": "gm2",
                "audience": "alice",
                "audience_kind": "human",
                "key": "keyA",
            },
        )

    frames = await _tail_collect(wired, _inject, identity=_identity(user_id="keyA", owner="alice"))
    assert _event_ids(frames, "interaction.answered") == ["mine"]
    assert _event_ids(frames, "interaction.removed") == ["mine2"]


async def test_administrator_stream_terminal_sees_the_unaddressed_and_the_service_principal_s_alone(wired):
    async def _inject():
        ev = wired.store.events_key
        wired.fake._xadd(
            ev,
            {
                "type": "interaction.answered",
                "interaction_id": "a1",
                "group_id": "ga",
                "audience": "alice",
                "audience_kind": "human",
            },
        )
        wired.fake._xadd(ev, {"type": "interaction.answered", "interaction_id": "o1", "group_id": "go"})
        wired.fake._xadd(
            ev,
            {
                "type": "interaction.answered",
                "interaction_id": "s1",
                "group_id": "gs",
                "audience": "svc",
                "audience_kind": "service",
            },
        )

    frames = await _tail_collect(wired, _inject, identity=_identity(user_id="op1", is_admin=True))
    assert sorted(_event_ids(frames, "interaction.answered")) == ["o1", "s1"]


async def test_restricted_stream_live_add_other_identity_not_emitted(wired):
    # A live ADD (arriving after cursor capture) addressed to bob must NOT reach the
    # restricted keyA caller — the live-add path filters on the record's audience.
    async def _inject():
        await _seed_addressed(wired, "b1", "gb", "bob")

    frames = await _tail_collect(wired, _inject, identity=_identity(user_id="keyA", owner="alice"))
    assert _add_ids(frames) == []


async def test_restricted_stream_live_add_own_identity_emitted_and_terminal_delivered(wired):
    # A live ADD of keyA's ask IS emitted, and its subsequent answered frame — which carries
    # the ask's address in the event payload — is delivered to the keyA caller.
    async def _inject():
        await _seed_addressed(wired, "a1", "ga", "alice", key="keyA")
        await wired.store.record_answer(
            wired.fake,
            InteractionResponse(interaction_id="a1", answer="x", answered_by="t", answered_at=datetime.now(UTC)),
            "ga",
            reply_ttl=60,
        )

    frames = await _tail_collect(wired, _inject, identity=_identity(user_id="keyA", owner="alice"))
    assert _add_ids(frames) == ["a1"]
    assert _event_ids(frames, "interaction.answered") == ["a1"]


async def test_stream_add_frame_carries_no_ticket_field(wired):
    # The ticket-containment invariant: no add frame carries a ticket for ANY caller,
    # so a restricted caller consuming the stream can never obtain one — the callback
    # door (channel-only ticket delivery) stays the sole ticket-bearing surface.
    assert "ticket" not in pending_frame(_external_request(wired.store))
    assert "ticket" not in pending_frame(_plain_request(wired.store, AnswerFormat.TEXT, audience="alice"))


async def test_stream_off_when_store_unconfigured_returns_501(wired):
    # The stream door answers a plain 501+code up front rather than opening a 200 SSE
    # body that dies mid-stream reaching for an absent Redis — never a StreamingResponse.
    from starlette.responses import JSONResponse, StreamingResponse

    wired.monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    wired.monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    resp = await router.stream(make_request("GET"))
    assert isinstance(resp, JSONResponse)
    assert not isinstance(resp, StreamingResponse)
    assert resp.status_code == 501
    body = response_json(resp)
    assert body["code"] == "interactions-not-configured"
    assert "error" in body
