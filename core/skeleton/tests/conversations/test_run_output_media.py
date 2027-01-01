"""The media a run's answer names: a pending upload of the principal the run acts as becomes the record's before the
channel is handed the answer, and an id no write may take makes the answer the turn's error outcome.

A live tool turn's answer, a parked turn's late completion and a session's reply follow the one rule.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

import pytest
from tai42_contract.channels import ReplyOption
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, PARK_COMPLETION_SUCCEEDED
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import session_replies
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.record_write import RecordWriteMixin
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.runs.chokepoint import delivery_fire
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.settings.media_ingest import media_retention_settings

from .._deployment_settings import set_public_base_url
from .._fakes.caller_identity import caller_identity, executing_as
from .conftest import FakeManager, _channel_route, _settle, _store, _tool_channel_route, _wire, _wire_tool
from .fetched_media import (
    FORM_SCHEMA,
    PICTURE,
    FetchingChannel,
    Uploads,
    configured_media_store,
    media_id,
    picture_pages,
    served,
    stored_ask_image,
    uploads_of,
)
from .pairing_harness import pairing_channel_route, seed_target_config, wire_pairing

_BASE = "https://box.example/tai"
_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_RAN_AS = "svc"
_OK = [ReplyOption(text="Ok").model_dump(mode="json")]
_ERROR_LINE = "Sorry, something went wrong handling your message. Please try again."


@dataclass
class _Line:
    channel: FetchingChannel
    uploads: Uploads


@pytest.fixture
async def line(conversations_env: Any, monkeypatch: pytest.MonkeyPatch, fake_client_ctx: Any) -> AsyncIterator[_Line]:
    set_public_base_url(monkeypatch, _BASE)
    configured_media_store(monkeypatch, fake_client_ctx)
    for name in ("tool-line", "line"):
        conversations_env.seed_route(name)

    async def nothing_queued(session_id: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(session_replies, "queued_input_messages", nothing_queued)
    channel = FetchingChannel()
    programmed = _channel_route(our_identity="+15550009999").model_copy(
        update={"reply_expr": TemplatedText(content=".structured")}
    )
    manager = FakeManager(_tool_channel_route(), programmed)
    _wire(monkeypatch, manager, channel)
    async with uploads_of(monkeypatch, manager) as uploads:
        yield _Line(channel, uploads)


def _parts(*parts: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"message": "here it is", **part} for part in parts]


def _file(named: str, *, base: str = "") -> dict[str, str]:
    return {"kind": "image", "url": f"{base}{MEDIA_ROUTE_PREFIX}{named}"}


def _form(named: str) -> dict[str, Any]:
    pages = picture_pages(f"{MEDIA_ROUTE_PREFIX}{named}")
    return {"schema": FORM_SCHEMA, "pages": [page.model_dump(mode="json") for page in pages]}


async def _turn_answer(monkeypatch: pytest.MonkeyPatch, answer: list[dict[str, Any]]) -> str:
    _wire_tool(monkeypatch, lambda _kwargs: answer)
    return await intake_module.accept(
        "twilio", _IDENTITY, _ADDRESS, _ADDRESS, "hi", "P1", medium_message_id=None, reply_to_medium_message_id=None
    )


async def _late_completion(monkeypatch: pytest.MonkeyPatch, answer: list[dict[str, Any]]) -> str:
    with executing_as(caller_identity("svc-key", owner=_RAN_AS)), delivery_fire("c-1"):
        await completion_delivery_module.deliver_tool_completion(
            f"bridge:tool-line:{_ADDRESS}",
            "c-1",
            answer,
            PARK_COMPLETION_SUCCEEDED,
            route_name="tool-line",
            client_address=_ADDRESS,
            inbound_kind="message",
            target_name="echo-tool",
        )
    return "c-1"


async def _session_reply(
    monkeypatch: pytest.MonkeyPatch,
    answer: list[dict[str, Any]],
    *,
    inbound_kind: Literal["message", "event"] = "message",
    engine_originated: bool = False,
) -> str:
    await send_session_reply(
        SessionReply(
            reply_id="session-s1-7",
            route_name="line",
            address=_ADDRESS,
            text="here it is",
            inbound_kind=inbound_kind,
            session_id="s1",
            structured=answer,  # type: ignore[arg-type]
            engine_originated=engine_originated,
        )
    )
    return "session-s1-7"


type _Answering = Callable[[pytest.MonkeyPatch, list[dict[str, Any]]], Awaitable[str]]

_DOORS = pytest.mark.parametrize(
    "answering",
    [
        pytest.param(_turn_answer, id="a turn's answer"),
        pytest.param(_late_completion, id="a late completion"),
        pytest.param(_session_reply, id="a session's reply"),
    ],
)


async def _written(
    answering: _Answering, monkeypatch: pytest.MonkeyPatch, answer: list[dict[str, Any]]
) -> ConversationRecord:
    message_id = await answering(monkeypatch, answer)
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


@_DOORS
async def test_an_upload_of_the_run_s_principal_is_served_to_the_channel_that_fetches_it(line, monkeypatch, answering):
    picture, second, banner, drawn = media_id("p"), media_id("s"), media_id("b"), media_id("d")
    for named in (picture, second, banner, drawn):
        await line.uploads.upload(named, _RAN_AS)

    record = await _written(
        answering,
        monkeypatch,
        _parts(
            {"media": [_file(picture)]},
            {"media": [_file(second, base=_BASE)], "header": _file(banner), "options": _OK},
            _form(drawn),
        ),
    )

    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert line.channel.fetched == [PICTURE, PICTURE, PICTURE, PICTURE]
    pending_ends = time.time() + media_retention_settings().pending_ttl_seconds
    assert conversations_settings().answer_retention_ttl_seconds > media_retention_settings().pending_ttl_seconds
    for named in (picture, second, banner, drawn):
        assert await line.uploads.owner(named) == (False, ROUTE_RECORD_MEDIA_KIND, record.message_id)
        assert (await line.uploads.store.score(named) or 0) > pending_ends


@_DOORS
@pytest.mark.parametrize("place", ["media", "header", "form"])
@pytest.mark.parametrize("case", ["another's", "expired", "unknown"])
async def test_an_id_the_run_may_not_take_makes_the_answer_the_turn_s_error_outcome(
    line, monkeypatch, answering, case, place
):
    mine, refused = media_id("m"), media_id("r")
    await line.uploads.upload(mine, _RAN_AS)
    await line.uploads.refused(case, refused, _RAN_AS)
    named = {
        "media": {"media": [_file(refused)]},
        "header": {"header": _file(refused), "options": _OK},
        "form": _form(refused),
    }[place]

    record = await _written(answering, monkeypatch, _parts({"media": [_file(mine)]}, named))

    assert (record.answer_status, record.answer, record.answer_parts) == ("error", _ERROR_LINE, None)
    assert record.error == f"media {refused} is unknown, expired or not yours"
    assert [(sent.message, sent.media, sent.header) for sent in line.channel.sends] == [(_ERROR_LINE, None, None)]
    assert await line.uploads.left_as_uploaded(mine, _RAN_AS)


@pytest.mark.parametrize(
    "answering",
    [
        pytest.param(partial(_session_reply, engine_originated=True), id="the session's engine"),
        pytest.param(partial(_session_reply, inbound_kind="event"), id="an event"),
    ],
)
async def test_an_id_a_session_s_reply_to_no_participant_s_turn_may_not_take_sends_nothing_and_is_logged_as_an_error(
    line, monkeypatch, caplog, answering
):
    refused = media_id("r")

    with caplog.at_level(logging.WARNING):
        record = await _written(answering, monkeypatch, _parts({"media": [_file(refused)]}))

    assert (record.delivery_status, record.answer_status, record.answer) == (DeliveryStatus.SILENT, "error", None)
    assert record.error == f"media {refused} is unknown, expired or not yours"
    assert line.channel.sends == []
    lines = [(logged.levelname, logged.getMessage()) for logged in caplog.records]
    assert [(level, text) for level, text in lines if "session-s1-7" in text] == [
        (
            "WARNING",
            "conversations: the answer of record session-s1-7 on route 'line' names a media it cannot take: "
            f"{record.error}",
        ),
        (
            "ERROR",
            "conversations: session reply session-s1-7 on route 'line' failed and owes the participant no line; "
            "nothing is sent to them and the record carries the error: reply_failed",
        ),
    ]


@_DOORS
async def test_an_ask_s_stored_image_and_an_outside_url_are_answered_claimed_by_nothing(
    line, monkeypatch, fake_redis, fake_client_ctx, answering
):
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    outside = {"kind": "image", "url": "https://cdn.example/p.png"}

    record = await _written(answering, monkeypatch, _parts({"media": [_file(stored), outside]}))

    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert line.channel.fetched == [PICTURE]
    assert await line.uploads.store.get(stored) is None


async def test_an_answer_whose_record_write_fails_leaves_the_upload_the_principal_s_own(line, monkeypatch):
    picture = media_id("p")
    await line.uploads.upload(picture, _RAN_AS)

    async def failing(self: object, *args: object, **kwargs: object) -> str:
        raise ConnectionError("the record store is gone")

    with monkeypatch.context() as broken:
        broken.setattr(RecordWriteMixin, "create_record", failing)
        with pytest.raises(ConnectionError):
            await _late_completion(monkeypatch, _parts({"media": [_file(picture)]}))

    assert await line.uploads.left_as_uploaded(picture, _RAN_AS)
    await _late_completion(monkeypatch, _parts({"media": [_file(picture)]}))
    assert await line.uploads.owner(picture) == (False, ROUTE_RECORD_MEDIA_KIND, "c-1")


async def test_a_refused_answer_still_carries_the_greeting_its_thread_is_owed(line, conversations_env, monkeypatch):
    seed_target_config(conversations_env, greeting_template="Welcome!")
    channel = FetchingChannel()
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), channel)
    _wire_tool(monkeypatch, lambda _kwargs: _parts({"media": [served(media_id("u")).model_dump(mode="json")]}))

    message_id = await intake_module.accept(
        "twilio", _IDENTITY, _ADDRESS, _ADDRESS, "hi", "P1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    assert [sent.message for sent in channel.sends] == ["Welcome!", _ERROR_LINE]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error == f"media {media_id('u')} is unknown, expired or not yours"
