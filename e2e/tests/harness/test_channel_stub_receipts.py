"""Harness self-tests for the twilio and whatsapp stubs' automatic delivery receipts: each accepted
send but a whatsapp reaction is followed by the genuinely signed ``delivered`` status the stub's own
``build_status`` makes, posted by whatsapp to the door a test sets and by twilio to the address the
send named; a withheld send gets none; a receipt the deployment refuses is kept as a failure until
drained."""

from __future__ import annotations

from collections.abc import Iterator
from typing import NamedTuple

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.channel_stubs import FakeTwilio, FakeWhatsApp, ReceiptDoor
from tai42_e2e.ports import allocate_port
from tai42_e2e.started_servers import started

pytestmark = pytest.mark.needs("no-stack")

_SECRET = "receipt-secret"
_DOOR_PATH = "/status"


class _Post(NamedTuple):
    """One post a door took: the path as it was sent, percent-encoded, the headers and the body."""

    path: str
    headers: dict[str, str]
    body: bytes


class _Door:
    """A status door that records every post at or under it and answers ``status_code``."""

    def __init__(self) -> None:
        self.posts: list[_Post] = []
        self.status_code = 200
        self.port = allocate_port()
        app = FastAPI()

        @app.post("/{path:path}")
        async def status(request: Request) -> Response:
            path = request.scope["raw_path"].decode("ascii")
            self.posts.append(_Post(path, dict(request.headers), await request.body()))
            return Response(status_code=self.status_code)

        self._server = ThreadedServer(app, "127.0.0.1", self.port)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{_DOOR_PATH}"

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()


@pytest.fixture
def door() -> Iterator[_Door]:
    yield from started(_Door())


@pytest.fixture
def whatsapp() -> Iterator[FakeWhatsApp]:
    yield from started(FakeWhatsApp())


@pytest.fixture
def twilio() -> Iterator[FakeTwilio]:
    yield from started(FakeTwilio())


async def _whatsapp_send(stub: FakeWhatsApp, body: str) -> str:
    async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
        resp = await client.post(
            "/PN-1/messages",
            json={"messaging_product": "whatsapp", "to": "15550001", "type": "text", "text": {"body": body}},
        )
    assert resp.status_code == 200
    return resp.json()["messages"][0]["id"]


async def _twilio_send(stub: FakeTwilio, body: str, *, callback: str | None, auth_token: str = _SECRET) -> str:
    form = {"To": "+1", "From": "+2", "Body": body}
    if callback is not None:
        form["StatusCallback"] = callback
    async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
        resp = await client.post("/Accounts/AC1/Messages.json", data=form, auth=("AC1", auth_token))
    assert resp.status_code == 201
    return resp.json()["sid"]


async def _posts(door: _Door, count: int) -> list[_Post]:
    async def arrived() -> list[_Post] | None:
        return door.posts if len(door.posts) >= count else None

    return await wait_for_async(arrived, deadline=5.0, message=f"fewer than {count} receipts reached the door")


async def _no_post(door: _Door) -> None:
    async def posted() -> list[_Post] | None:
        return door.posts or None

    await wait_absent_async(posted, window=0.5, interval=0.05, message="a receipt was posted")


async def test_whatsapp_posts_a_signed_delivered_status_for_each_send(whatsapp: FakeWhatsApp, door: _Door) -> None:
    await _whatsapp_send(whatsapp, "before the door")
    await _no_post(door)

    whatsapp.receipts.door = ReceiptDoor(door.url, _SECRET)
    wamid = await _whatsapp_send(whatsapp, "hello")

    ((_, headers, body),) = await _posts(door, 1)
    expected = whatsapp.build_status(
        app_secret=_SECRET, phone_number_id="PN-1", wamid=wamid, status="delivered", recipient_id="15550001"
    )
    assert body == expected.body
    assert headers["x-hub-signature-256"] == expected.headers["X-Hub-Signature-256"]
    assert whatsapp.receipts.drain_failures() == []


async def test_whatsapp_reports_a_send_to_a_persons_id_delivered(whatsapp: FakeWhatsApp, door: _Door) -> None:
    whatsapp.receipts.door = ReceiptDoor(door.url, _SECRET)
    async with httpx.AsyncClient(base_url=whatsapp.api_base_url, timeout=5.0) as client:
        resp = await client.post(
            "/PN-1/messages", json={"recipient": "US.abc1", "type": "text", "text": {"body": "hello"}}
        )

    ((_, _, body),) = await _posts(door, 1)
    expected = whatsapp.build_status(
        app_secret=_SECRET,
        phone_number_id="PN-1",
        wamid=resp.json()["messages"][0]["id"],
        status="delivered",
        recipient_user_id="US.abc1",
    )
    assert body == expected.body


async def test_twilio_reports_each_send_to_its_own_callback_under_its_own_token(
    twilio: FakeTwilio, door: _Door
) -> None:
    # The number stands percent-encoded in the address, which is signed as it was named.
    callbacks = {"key-1": f"{door.url}/%2B15550001", "key-2": f"{door.url}/whatsapp%3A%2B15550002"}
    for count, (auth_token, callback) in enumerate(callbacks.items(), start=1):
        sid = await _twilio_send(twilio, "hello", callback=callback, auth_token=auth_token)

        path, headers, body = (await _posts(door, count))[-1]
        expected = twilio.build_status(auth_token=auth_token, public_url=callback, message_sid=sid, status="delivered")
        assert callback.endswith(path)
        assert body == expected.body
        assert headers["x-twilio-signature"] == expected.headers["X-Twilio-Signature"]
        assert twilio.messages[-1]["status_callback"] == callback
    assert twilio.receipts.drain_failures() == []


async def test_twilio_reports_no_send_that_names_no_callback_or_is_withheld(twilio: FakeTwilio, door: _Door) -> None:
    twilio.receipts.withhold("quiet-1")
    await _twilio_send(twilio, "hello", callback=None)
    await _twilio_send(twilio, "a quiet-1 part", callback=door.url)
    await _no_post(door)


async def test_a_mark_read_gets_no_receipt(whatsapp: FakeWhatsApp, door: _Door) -> None:
    whatsapp.receipts.door = ReceiptDoor(door.url, _SECRET)
    async with httpx.AsyncClient(base_url=whatsapp.api_base_url, timeout=5.0) as client:
        resp = await client.post(
            "/PN-1/messages", json={"messaging_product": "whatsapp", "status": "read", "message_id": "wamid.in"}
        )
    assert resp.status_code == 200
    await _no_post(door)


async def test_a_withheld_send_gets_no_receipt(whatsapp: FakeWhatsApp, door: _Door) -> None:
    whatsapp.receipts.door = ReceiptDoor(door.url, _SECRET)
    whatsapp.receipts.withhold("quiet-1")

    await _whatsapp_send(whatsapp, "a quiet-1 part")
    await _no_post(door)
    await _whatsapp_send(whatsapp, "a loud part")
    assert len(await _posts(door, 1)) == 1


async def test_a_refused_receipt_is_kept_until_drained_across_a_reset(twilio: FakeTwilio, door: _Door) -> None:
    door.status_code = 403
    sid = await _twilio_send(twilio, "hello", callback=door.url)
    twilio.reset()

    async def drained() -> list[str] | None:
        return twilio.receipts.drain_failures() or None

    (failure,) = await wait_for_async(drained, deadline=5.0, message="the refused receipt was not kept")
    assert sid in failure
    assert "HTTP 403" in failure
    assert len(door.posts) == 1
    assert twilio.receipts.drain_failures() == []
