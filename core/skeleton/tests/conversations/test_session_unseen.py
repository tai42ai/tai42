"""A session's read of its address's thread: each rule of the tool target's read, as a session meets it.

A session's turn reads the thread newest first to the session's newest turn whose kind it handed the message, then
reads again what that turn left waiting. Its rules differ from a tool target's where the session's turn differs: a
turn that started the session is its stop whatever its outcome, since the kind was handed the message; every record
naming the session that no participant sent is its own words; a message waits while it has no outcome or while its
input is not yet taken on the session's queue, and a waiting message is never listed. The read is driven over the real
record store on the faked Redis; the session's queue is the ids each case passes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tai42_contract.conversations import AnswerPart, Person, PersonAddress
from tai42_contract.interactions import (
    MEDIA_ROUTE_PREFIX,
    ConvertedMedia,
    DisplayBlock,
    FieldElement,
    FormPage,
    LocationElement,
    MediaItem,
    MediaKind,
)

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.models import ConversationRecord, MemoryAppended, TurnTarget
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.conversations.turn_handing import TurnHanding
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.interactions.media_claims import ClaimingKind, MediaClaimed, claim_media

from .conftest import FakeManager, _channel_route, _store, _wire, media_meta_on_fakeredis, put_media_meta
from .session_route_wiring import SESSION
from .thread_records import (
    THREAD,
    THREAD_BASE_EPOCH,
    client_record,
    operator_record,
    seed,
    send_record,
    session_reply_record,
    started_record,
)

OTHER = "s-2"
# The turn's own message: newer than every record a case seeds before it.
OWN = "own"
_OWN_AT = THREAD_BASE_EPOCH + 10_000


def _client(
    message_id: str,
    at: float,
    *,
    status: str = "silent",
    target: TurnTarget | None = ("session", SESSION),
    target_action: str | None = "none",
    **over: Any,
) -> ConversationRecord:
    """A participant's record at ``at`` with the outcome ``status`` names, delivered to ``target``."""
    return client_record(message_id, at, status=status, target=target, target_action=target_action, **over)


def _started(message_id: str, at: float, *, session: str = SESSION, **over: Any) -> ConversationRecord:
    """A message whose turn handed ``session``'s kind its input."""
    return started_record(message_id, at, session=session, **over)


def _before_kind(message_id: str, at: float, **over: Any) -> ConversationRecord:
    """A message delivered to the session whose turn ended ``error`` before its kind ran."""
    return _client(message_id, at, status="error", **over)


def _intake(message_id: str, at: float, **over: Any) -> ConversationRecord:
    """A message still at intake: no outcome and no target yet."""
    return _client(message_id, at, status="pending", target=None, target_action=None, **over)


def _operator(
    message_id: str, at: float, *, session: str | None = None, status: str = "answered", **over: Any
) -> ConversationRecord:
    """An ``operator`` record: a hand send, or (``session``) that session's reply."""
    if session is None:
        return operator_record(message_id, at, operator_send=True, status=status, **over)
    return session_reply_record(message_id, at, session=session, status=status, **over)


@pytest.fixture
def thread(conversations_env, monkeypatch):
    """The real record store on the faked Redis, behind a manager serving the session-targeted ``line`` route."""
    conversations_env.seed_route("line")
    conversations_env.seed_route("other")
    manager = FakeManager(_channel_route(target_kind="session"), _channel_route("other", target_kind="session"))
    _wire(monkeypatch, manager)
    return manager


async def _read(
    *, session: str = SESSION, queued: tuple[str, ...] = (), thread_id: str = THREAD, carried: tuple[str, ...] = ()
) -> unseen_module.ThreadUnseen:
    """``session``'s read for its turn on :data:`OWN`, seeded on its first read, its batch carrying ``carried``."""
    own = await _store().get_record(OWN)
    if own is None:
        own = _client(OWN, _OWN_AT, target=("session", session), thread_id=thread_id)
        await seed(own)

    async def _queued() -> frozenset[str]:
        return frozenset(queued)

    return await unseen_module.read_session_unseen(
        "line", thread_id, session_id=session, own=own, skip=frozenset({OWN, *carried}), read_queued=_queued
    )


def _ids(unseen: unseen_module.ThreadUnseen) -> list[str]:
    return [record.message_id for record in unseen.records]


# -- the classification, one rule per case -------------------------------------------------


@pytest.mark.parametrize("stop_status", ["answered", "silent", "error"])
async def test_the_session_s_started_turn_is_the_stop_whatever_its_outcome(thread, stop_status):
    await seed(
        _before_kind("c0", THREAD_BASE_EPOCH),
        _started("c1", THREAD_BASE_EPOCH + 1, status=stop_status),
        _before_kind("c2", THREAD_BASE_EPOCH + 2),
    )

    unseen = await _read()

    assert _ids(unseen) == ["c2"]
    assert unseen.truncated is False


async def test_the_turn_s_own_message_is_skipped(thread):
    await seed(_started("c1", THREAD_BASE_EPOCH + 1), _before_kind("c2", THREAD_BASE_EPOCH + 2))

    assert _ids(await _read()) == ["c2"]


async def test_a_message_the_turn_s_own_message_took_the_place_of_before_its_delivery_is_unseen(thread):
    await seed(
        _started("c1", THREAD_BASE_EPOCH + 1),
        _client("s2", THREAD_BASE_EPOCH + 2, status="superseded", target=None, target_action=None, successor_id=OWN),
    )

    assert _ids(await _read()) == ["s2"]


async def test_a_message_the_turn_s_own_batch_carries_is_never_unseen(thread):
    await seed(
        _started("c1", THREAD_BASE_EPOCH + 1),
        _client("s2", THREAD_BASE_EPOCH + 2, status="superseded", target=None, target_action=None, successor_id=OWN),
        _client("m3", THREAD_BASE_EPOCH + 3, status="merged", target=None, target_action=None, successor_id=OWN),
    )

    assert _ids(await _read(carried=("s2", "m3"))) == []


async def test_the_session_s_own_words_are_never_unseen_and_the_walk_goes_past_them_to_its_turn(thread):
    await seed(
        _before_kind("c0", THREAD_BASE_EPOCH),
        _started("p", THREAD_BASE_EPOCH + 1),
        _operator("o", THREAD_BASE_EPOCH + 2),
        _before_kind("e", THREAD_BASE_EPOCH + 3),
        _operator("r", THREAD_BASE_EPOCH + 4, session=SESSION),
        send_record("a", THREAD_BASE_EPOCH + 5, session=SESSION),
    )

    assert _ids(await _read()) == ["o", "e"]
    assert _ids(await _read(session=OTHER)) == ["c0", "p", "o", "e", "r", "a"]


async def test_a_failed_send_of_the_session_s_own_is_still_its_own(thread):
    await seed(
        _started("c1", THREAD_BASE_EPOCH + 1), _operator("r", THREAD_BASE_EPOCH + 2, session=SESSION, status="error")
    )

    assert _ids(await _read()) == []


@pytest.mark.parametrize(
    ("status", "target", "target_action"),
    [
        ("silent", None, "none"),
        ("answered", ("session", SESSION), "none"),
        ("error", None, None),
        ("error", ("session", SESSION), "none"),
        ("silent", ("session", OTHER), "started"),
    ],
    ids=["manual-turn", "answered-by-a-line", "stranded-redrive", "ended-before-the-kind", "another-session-s-turn"],
)
async def test_a_message_whose_turn_never_handed_the_session_its_kind_is_unseen(thread, status, target, target_action):
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status=status, target=target, target_action=target_action),
    )

    assert _ids(await _read()) == ["c1"]


async def test_two_messages_ended_before_the_kind_are_both_unseen_oldest_first(thread):
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _before_kind("c1", THREAD_BASE_EPOCH + 1),
        _before_kind("c2", THREAD_BASE_EPOCH + 2),
    )

    unseen = await _read()

    assert _ids(unseen) == ["c1", "c2"]
    assert [line.record_id for line in unseen.lines] == ["c1", "c1", "c2", "c2"]


async def test_a_message_at_intake_older_than_the_turn_s_own_waits_and_is_never_listed(thread):
    await seed(_started("c0", THREAD_BASE_EPOCH), _intake("c1", THREAD_BASE_EPOCH + 1))

    unseen = await _read()

    assert _ids(unseen) == []
    assert unseen.waiting == ("c1",)
    assert unseen.lines == ()


async def test_a_newer_message_neither_listed_nor_left_waiting(thread):
    await seed(
        _started("c0", THREAD_BASE_EPOCH), _before_kind("c1", THREAD_BASE_EPOCH + 1), _intake("next", _OWN_AT + 1)
    )

    unseen = await _read()

    assert _ids(unseen) == ["c1"]
    assert unseen.waiting == ()


async def test_a_message_whose_input_waits_on_the_queue_is_never_listed_with_what_rides_with_it(thread):
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1),
        send_record("s1", THREAD_BASE_EPOCH + 1.5, turn="c1"),
        _operator("o", THREAD_BASE_EPOCH + 2),
    )

    unseen = await _read(queued=("c1",))

    assert _ids(unseen) == ["o"]
    assert unseen.waiting == ("c1", "s1")


async def test_an_operator_send_is_unseen(thread):
    await seed(_started("c0", THREAD_BASE_EPOCH), _operator("op1", THREAD_BASE_EPOCH + 1))

    assert _ids(await _read()) == ["op1"]


async def test_a_send_outside_any_turn_is_unseen(thread):
    await seed(_started("c0", THREAD_BASE_EPOCH), send_record("s1", THREAD_BASE_EPOCH + 1))

    assert _ids(await _read()) == ["s1"]


async def test_a_send_inside_a_turn_ended_before_the_kind_is_surfaced_with_it(thread):
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _before_kind("c1", THREAD_BASE_EPOCH + 1),
        send_record("s1", THREAD_BASE_EPOCH + 1.5, turn="c1"),
    )

    assert _ids(await _read()) == ["c1", "s1"]


async def test_a_send_inside_the_session_s_started_turn_is_not_surfaced(thread):
    await seed(
        _before_kind("c0", THREAD_BASE_EPOCH),
        _started("c1", THREAD_BASE_EPOCH + 1),
        send_record("s1", THREAD_BASE_EPOCH + 1.5, turn="c1"),
        _before_kind("c2", THREAD_BASE_EPOCH + 2),
    )

    assert _ids(await _read()) == ["c2"]


@pytest.mark.parametrize(
    ("successor", "expected"),
    [("ended-before-the-kind", ["m1", "c2"]), ("started", [])],
)
async def test_a_merged_record_rides_with_its_successor(thread, successor, expected):
    successor_record = (
        _before_kind("c2", THREAD_BASE_EPOCH + 2)
        if successor == "ended-before-the-kind"
        else _started("c2", THREAD_BASE_EPOCH + 2)
    )
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("m1", THREAD_BASE_EPOCH + 1, status="merged", target=None, target_action=None, successor_id="c2"),
        successor_record,
    )

    assert _ids(await _read()) == expected


async def test_the_first_turn_after_a_turn_answered_by_a_line_alone_reads_it(thread):
    await seed(_client("c1", THREAD_BASE_EPOCH + 1, status="answered", target=None))

    assert _ids(await _read()) == ["c1"]


async def test_a_person_thread_reads_every_route_the_person_spans(thread, conversations_env):
    now = datetime.now(UTC)
    person = Person(
        person_id="15550002222",
        target_kind="session",
        target_name=SESSION,
        created_at=now,
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=["line", "other"],
                our_identity="+15550001111",
                address="+15550002222",
                linked_at=now,
            )
        ],
    )
    conversations_env.seed_person(person)
    person_thread = person_thread_id(person.person_id)
    await seed(
        _started("r1", THREAD_BASE_EPOCH + 1, thread_id=person_thread),
        _before_kind("r2", THREAD_BASE_EPOCH + 2, route_name="other", thread_id=person_thread),
        _client("r3", THREAD_BASE_EPOCH + 3, thread_id=person_thread, target=None),
    )

    assert _ids(await _read(thread_id=person_thread)) == ["r2", "r3"]


async def test_a_walk_past_the_budget_is_truncated_and_warned(thread, monkeypatch, caplog):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)
    await seed(*(_before_kind(f"c{n}", THREAD_BASE_EPOCH + n) for n in range(5)))

    with caplog.at_level(logging.WARNING):
        unseen = await _read()

    assert unseen.truncated is True
    # The walk reads the turn's own message first, then the two newest within the budget.
    assert _ids(unseen) == ["c3", "c4"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("line" in message and THREAD in message for message in warnings)


async def test_a_reread_past_the_budget_warns_with_the_unseen_records_handed(thread, monkeypatch, caplog):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 4)
    await seed(
        *(_before_kind(f"a{n}", THREAD_BASE_EPOCH + n) for n in range(1, 4)),
        _started("s", THREAD_BASE_EPOCH + 4, unseen_pending=["a1", "a2", "a3"]),
        _before_kind("x", THREAD_BASE_EPOCH + 5),
    )

    with caplog.at_level(logging.WARNING):
        unseen = await _read()

    assert unseen.truncated is True
    assert _ids(unseen) == ["a3", "x"]
    [warning] = [r.getMessage() for r in caplog.records if r.name == unseen_module.logger.name]
    assert "the turn is handed the 2 unseen records found within it" in warning


# -- the projection -----------------------------------------------------------------------


async def test_a_line_is_what_the_participant_saw_and_never_the_error_detail(thread):
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _before_kind("c1", THREAD_BASE_EPOCH + 1),
        _operator("op2", THREAD_BASE_EPOCH + 2),
    )

    lines = (await _read()).lines

    assert [(line.record_id, line.role, line.content) for line in lines] == [
        ("c1", "user", "text c1"),
        ("c1", "assistant", "answer c1"),
        ("op2", "assistant", "line op2"),
    ]
    assert all("internal detail" not in line.content for line in lines)


# Stored media ids, each the 43 characters the platform mints, and the served references a message carries them by.
_PHOTO_ID, _DOC_ID = (f"{name}{'a' * (43 - len(name))}" for name in ("photo", "doc"))
_PHOTO = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{_PHOTO_ID}")
_DOC = MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{_DOC_ID}", filename="report.pdf")


def _lines(unseen: unseen_module.ThreadUnseen) -> list[tuple[str, str, str, tuple[str, ...]]]:
    return [(line.record_id, line.role, line.content, line.attachments) for line in unseen.lines]


def _sent(message: str, *media: MediaItem) -> AnswerPart:
    return AnswerPart(message=message, media=list(media))


def _pick_under(header: MediaItem) -> AnswerPart:
    """A choice whose only media is its ``header``."""
    return AnswerPart.model_validate(
        {"message": "pick one", "options": [{"kind": "reply", "id": "a", "text": "A"}], "header": header.model_dump()}
    )


async def _read_for_tool() -> unseen_module.ThreadUnseen:
    """The read of the same thread for a tool target's turn on :data:`OWN`, the session's read having seeded it."""
    own = await _store().get_record(OWN)
    assert own is not None
    return await unseen_module.read_unseen(
        "line", THREAD, target=("tool", "echo"), skip=frozenset({OWN}), after=(own.created_at, own.message_id)
    )


Hold = Callable[..., Awaitable[None]]


@pytest.fixture
async def hold(monkeypatch) -> AsyncIterator[Hold]:
    """The media store on a faked Redis; ``hold(*ids, pending=False)`` stores each id, bound to a record or pending."""
    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())

        async def stored(*media_ids: str, pending: bool = False) -> None:
            for media_id in media_ids:
                await put_media_meta(
                    store,
                    media_id,
                    pending=pending,
                    bound_record_id=None if pending else "c1",
                    expiry_at=time.time() + 1000,
                )

        yield stored


async def test_a_missed_message_s_files_are_its_line_s_attachments_by_their_media_ids(thread, hold):
    await hold(_PHOTO_ID, _DOC_ID)
    await seed(
        _started("c0", THREAD_BASE_EPOCH), _before_kind("c1", THREAD_BASE_EPOCH + 1, inbound_attachments=[_PHOTO, _DOC])
    )

    assert _lines(await _read()) == [
        ("c1", "user", "text c1", (_PHOTO_ID, _DOC_ID)),
        ("c1", "assistant", "answer c1", ()),
    ]


async def test_an_attachment_the_platform_does_not_serve_is_left_out_of_its_line_logged(thread, hold, caplog):
    await hold(_DOC_ID)
    elsewhere = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/photo.jpg")
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, target=None, inbound_attachments=[elsewhere, _DOC]),
    )

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        lines = _lines(await _read())

    assert lines == [("c1", "user", "text c1", (_DOC_ID,))]
    assert "an attachment of record c1 is no medium the platform serves" in caplog.text


async def test_a_read_logs_a_file_it_leaves_out_once_whatever_views_of_its_lines_are_taken(thread, caplog):
    elsewhere = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/photo.jpg")
    await seed(_started("c0", THREAD_BASE_EPOCH), _client("c1", THREAD_BASE_EPOCH + 1, inbound_attachments=[elsewhere]))

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        unseen = await _read()
        unseen.lines_block()
        unseen.lines_block()

    left_out = [r for r in caplog.records if "is no medium the platform serves" in r.getMessage()]
    assert len(left_out) == 1


async def test_a_tool_target_s_turn_lines_are_the_lines_a_session_is_handed_from_the_same_records(thread, hold):
    await hold(_PHOTO_ID, _DOC_ID)
    await seed(
        _before_kind("c1", THREAD_BASE_EPOCH + 1, inbound_attachments=[_DOC]),
        _operator("op2", THREAD_BASE_EPOCH + 2),
        _client("c3", THREAD_BASE_EPOCH + 3, target=None, inbound_text="[photo]", inbound_attachments=[_PHOTO]),
    )
    session = await _read()
    own = await _store().get_record(OWN)
    assert own is not None

    tool = await unseen_module.read_unseen(
        "line", THREAD, target=("tool", "echo"), skip=frozenset({OWN}), after=(own.created_at, own.message_id)
    )

    assert tool.lines_block() == [line.block() for line in session.lines]
    assert tool.lines_block() == [
        {"role": "user", "content": "text c1", "attachments": [_DOC_ID]},
        {"role": "assistant", "content": "answer c1", "attachments": []},
        {"role": "assistant", "content": "line op2", "attachments": []},
        {"role": "user", "content": "[photo]", "attachments": [_PHOTO_ID]},
    ]
    assert _ids(tool) == ["c1", "op2", "c3"]


async def test_a_missed_line_s_file_no_longer_held_is_left_out_of_every_target_s_lines_logged(thread, hold, caplog):
    await hold(_DOC_ID)
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, target=None, inbound_attachments=[_PHOTO, _DOC]),
    )

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        session = await _read()
        own = await _store().get_record(OWN)
        assert own is not None
        tool = await unseen_module.read_unseen(
            "line", THREAD, target=("tool", "echo"), skip=frozenset({OWN}), after=(own.created_at, own.message_id)
        )

    assert _lines(session) == [("c1", "user", "text c1", (_DOC_ID,))]
    assert tool.lines_block() == [
        {"role": "user", "content": "text c0", "attachments": []},
        {"role": "user", "content": "text c1", "attachments": [_DOC_ID]},
    ]
    left_out = [r.getMessage() for r in caplog.records if "is no longer held" in r.getMessage()]
    assert left_out == ["conversations: a file of record c1 is no longer held; it is left out of its line"] * 2


async def test_a_sent_message_s_files_are_its_assistant_line_s_attachments_on_every_target(thread, hold):
    await hold(_PHOTO_ID, _DOC_ID)
    parts = [AnswerPart(message="the report", media=[_DOC]), _pick_under(_PHOTO)]
    await seed(
        _operator("op1", THREAD_BASE_EPOCH + 1, answer="the report\n\npick one", answer_parts=parts),
        send_record("n2", THREAD_BASE_EPOCH + 2).model_copy(
            update={"answer": "a photo", "answer_parts": [_sent("a photo", _PHOTO)]}
        ),
        _client(
            "c3",
            THREAD_BASE_EPOCH + 3,
            status="answered",
            target=("tool", "other"),
            answer="done",
            answer_parts=[_sent("done", _DOC)],
        ),
    )

    session = await _read()
    tool = await _read_for_tool()

    assert _lines(session) == [
        ("op1", "assistant", "the report\n\npick one", (_DOC_ID, _PHOTO_ID)),
        ("n2", "assistant", "a photo", (_PHOTO_ID,)),
        ("c3", "user", "text c3", ()),
        ("c3", "assistant", "done", (_DOC_ID,)),
    ]
    assert tool.lines_block() == [line.block() for line in session.lines]


async def test_a_missed_file_carries_its_outcome_on_every_entry_that_holds_it_and_on_no_record(thread, hold):
    await hold(_PHOTO_ID, _DOC_ID)
    parts = [_sent("the report", _DOC), _pick_under(_DOC), _sent("a photo", _PHOTO)]
    await seed(
        _before_kind("c1", THREAD_BASE_EPOCH + 1, inbound_attachments=[_PHOTO, _DOC]),
        _operator("op2", THREAD_BASE_EPOCH + 2, answer="the report\n\npick one\n\na photo", answer_parts=parts),
    )
    await _read()
    tool = await _read_for_tool()
    plain = tool.block()
    outcome = ConvertedMedia(format="text/plain", tool="reader", url=f"{MEDIA_ROUTE_PREFIX}{'t' * 43}", text="Total 12")

    said, sent = cast("list[dict[str, Any]]", tool.block({_DOC.url: outcome})["entries"])

    photo = _PHOTO.model_dump(mode="json")
    doc = _DOC.model_dump(mode="json") | {"converted": outcome.model_dump(mode="json")}
    assert tool.media == [_PHOTO, _DOC, _DOC, _DOC, _PHOTO]
    assert said["inbound"]["attachments"] == [photo, doc]
    report, pick, last = sent["outcome"]["parts"]
    assert (report["media"], pick["header"], last["media"]) == ([doc], doc, [photo])
    assert tool.block() == plain
    assert "converted" not in str(plain)


async def test_a_sent_form_s_stored_picture_is_among_its_assistant_line_s_attachments(thread, hold, caplog):
    await hold(_PHOTO_ID)
    pictures = [DisplayBlock(kind="image", src=src) for src in ("https://cdn.example/p.png", _PHOTO.url)]
    filled = DisplayBlock(kind="image", slot="preview")
    form = AnswerPart(
        message="fill this in",
        schema={"type": "object", "properties": {"name": {"type": "string"}}},
        pages=[FormPage(title="Step one", elements=[*pictures, filled, FieldElement(kind="field", name="name")])],
    )
    await seed(_operator("op1", THREAD_BASE_EPOCH + 1, answer="fill this in", answer_parts=[form]))

    assert _lines(await _read()) == [("op1", "assistant", "fill this in", (_PHOTO_ID,))]
    assert "no medium the platform serves" not in caplog.text


async def test_a_sent_file_not_served_or_no_longer_held_is_left_out_of_its_line_logged(thread, hold, caplog):
    await hold(_DOC_ID)
    elsewhere = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/photo.jpg")
    await seed(
        _operator(
            "op1",
            THREAD_BASE_EPOCH + 1,
            answer="three files",
            answer_parts=[_sent("three files", elsewhere, _PHOTO, _DOC)],
        )
    )

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        assert _lines(await _read()) == [("op1", "assistant", "three files", (_DOC_ID,))]

    assert "an attachment of record op1 is no medium the platform serves" in caplog.text
    assert "a file of record op1 is no longer held; it is left out of its line" in caplog.text


def _other_s_answer(message_id: str, at: float, *parts: AnswerPart) -> ConversationRecord:
    """Another target's turn answering with ``parts``, none of them holding a text."""
    return _client(message_id, at, status="answered", target=("tool", "other"), answer="", answer_parts=list(parts))


async def test_an_answer_of_files_alone_is_a_line_with_no_text_on_every_target(thread, hold):
    await hold(_PHOTO_ID, _DOC_ID)
    await seed(
        _other_s_answer("c1", THREAD_BASE_EPOCH + 1, _sent("", _PHOTO), _sent("", _DOC)),
        send_record("n2", THREAD_BASE_EPOCH + 2).model_copy(update={"answer": "", "answer_parts": [_sent("", _PHOTO)]}),
    )

    session = await _read()
    tool = await _read_for_tool()

    assert _lines(session) == [
        ("c1", "user", "text c1", ()),
        ("c1", "assistant", "", (_PHOTO_ID, _DOC_ID)),
        ("n2", "assistant", "", (_PHOTO_ID,)),
    ]
    assert tool.lines_block() == [line.block() for line in session.lines]


async def test_an_answer_of_files_alone_is_no_line_to_the_target_that_gave_it(thread, hold):
    await hold(_PHOTO_ID)
    own = _client(OWN, _OWN_AT, target=("tool", "echo"))
    await seed(
        _client(
            "c1",
            THREAD_BASE_EPOCH + 1,
            status="answered",
            target=("tool", "echo"),
            target_action="taken",
            answer="",
            answer_parts=[_sent("", _PHOTO)],
        ),
        own,
    )

    assert [(line["role"], line["content"]) for line in (await _read_for_tool()).lines_block()] == [("user", "text c1")]


async def test_a_line_with_no_text_and_no_file_held_is_not_handed_logged_and_stays_projected(thread, hold, caplog):
    await hold(_DOC_ID)
    elsewhere = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/photo.jpg")
    await seed(
        _other_s_answer("c1", THREAD_BASE_EPOCH + 1, _sent("", _PHOTO)),
        _other_s_answer("c2", THREAD_BASE_EPOCH + 2, _sent("", elsewhere)),
        _other_s_answer("c3", THREAD_BASE_EPOCH + 3, _sent("", _PHOTO, _DOC)),
    )

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        unseen = await _read()

    assert [line for line in _lines(unseen) if line[1] == "assistant"] == [("c3", "assistant", "", (_DOC_ID,))]
    assert [entry for entry in unseen.projected if entry[1] == "assistant"] == [
        ("c1", "assistant"),
        ("c2", "assistant"),
        ("c3", "assistant"),
    ]
    not_handed = [r.getMessage() for r in caplog.records if "is not handed" in r.getMessage()]
    assert not_handed == [
        f"conversations: the assistant line of record {message_id} has no text and no file left; it is not handed"
        for message_id in ("c1", "c2")
    ]


async def test_an_answer_of_a_location_alone_is_no_line(thread):
    await seed(
        _other_s_answer("c1", THREAD_BASE_EPOCH + 1, AnswerPart(location=LocationElement(latitude=1.0, longitude=2.0)))
    )

    unseen = await _read()

    assert _lines(unseen) == [("c1", "user", "text c1", ())]
    assert unseen.projected == (("c1", "user"),)


async def test_a_line_handed_already_has_its_files_neither_asked_after_nor_logged(thread, hold, monkeypatch, caplog):
    await hold(_DOC_ID)
    elsewhere = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/photo.jpg")
    await seed(
        _client("c0", THREAD_BASE_EPOCH, target=("tool", "echo"), target_action="started", status="answered"),
        _client("c1", THREAD_BASE_EPOCH + 1, target=None, inbound_attachments=[elsewhere, _PHOTO, _DOC]),
        _client("m1", THREAD_BASE_EPOCH + 2, target=("tool", "echo"), target_action="started", status="error"),
    )
    stamp = MemoryAppended(target_kind="tool", target_name="echo", lines={"c1": ["user"]})
    await _store().mark_turn_handed(
        "m1", TurnHanding(target=("tool", "echo"), unseen_pending=[], memory_appended=stamp)
    )
    own = _client(OWN, _OWN_AT, target=("tool", "echo"))
    await seed(own)
    asked: list[str] = []
    held_media_ids = unseen_module.held_media_ids

    async def asking(media_ids: Collection[str]) -> frozenset[str]:
        asked.extend(media_ids)
        return await held_media_ids(media_ids)

    monkeypatch.setattr(unseen_module, "held_media_ids", asking)

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        tool = await unseen_module.read_unseen(
            "line", THREAD, target=("tool", "echo"), skip=frozenset({OWN}), after=(own.created_at, own.message_id)
        )

    assert tool.lines_block() == [{"role": "assistant", "content": "answer m1", "attachments": []}]
    assert asked == []
    assert [r.getMessage() for r in caplog.records if r.name == unseen_module.logger.name] == []


async def test_a_missed_line_s_pending_file_no_written_record_claims_is_left_out_logged(thread, hold, caplog):
    await hold(_PHOTO_ID, pending=True)
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, target=None, inbound_attachments=[_PHOTO]),
    )

    with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
        assert _lines(await _read()) == [("c1", "user", "text c1", ())]
    assert "a file of record c1 is no longer held" in caplog.text


async def test_a_missed_line_s_file_whose_record_is_written_unsettled_is_settled_by_the_held_check_and_handed(
    thread, hold, monkeypatch
):
    noted: set[tuple[str, str]] = set()

    async def names_media(record_id: str, media_id: str) -> bool:
        return (record_id, media_id) in noted

    monkeypatch.setitem(
        media_claims._KINDS, "note", ClaimingKind(name="note", names_media=names_media, retention_seconds=None)
    )
    store = InboundMediaMetaStore(ConversationsSettings())
    await store.put(
        _PHOTO_ID,
        mime="image/png",
        size=42,
        sha256="abc",
        filename="pic.png",
        kind=MediaKind.IMAGE,
        storage_path=f"inbound-media/{_PHOTO_ID}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + 1000,
        owner_principal="alice",
    )
    assert await claim_media(_PHOTO_ID, kind="note", record_id="n-1", principal="alice") is MediaClaimed.MADE
    noted.add(("n-1", _PHOTO_ID))
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, target=None, inbound_attachments=[_PHOTO]),
    )

    session = await _read()
    own = await _store().get_record(OWN)
    assert own is not None
    tool = await unseen_module.read_unseen(
        "line", THREAD, target=("tool", "echo"), skip=frozenset({OWN}), after=(own.created_at, own.message_id)
    )

    assert _lines(session) == [("c1", "user", "text c1", (_PHOTO_ID,))]
    assert {"role": "user", "content": "text c1", "attachments": [_PHOTO_ID]} in tool.lines_block()
    meta = await store.get(_PHOTO_ID)
    assert meta is not None
    assert (meta.pending, meta.bound_record_kind, meta.bound_record_id) == (False, "note", "n-1")


# -- below the stop: what the stop's own read left waiting ----------------------------------


async def test_a_message_failed_after_the_stop_left_it_waiting_reaches_the_next_turn(thread):
    await seed(_started("s", THREAD_BASE_EPOCH + 2, unseen_pending=["c1"]), _intake("c1", THREAD_BASE_EPOCH + 1))
    waiting = await _read()

    assert (
        await _store().complete_record(
            _client("c1", THREAD_BASE_EPOCH + 1, status="error", target=None, target_action=None)
        )
        == 1
    )
    failed = await _read()

    assert (_ids(waiting), waiting.waiting) == ([], ("c1",))
    assert (_ids(failed), failed.waiting) == (["c1"], ())


@pytest.mark.parametrize("waits_on", ["intake", "the-queue"])
async def test_what_rides_with_a_waiting_message_waits_with_it_and_reaches_the_turn_after_it_ends(thread, waits_on):
    anchor = _intake("c2", THREAD_BASE_EPOCH + 2) if waits_on == "intake" else _before_kind("c2", THREAD_BASE_EPOCH + 2)
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("m1", THREAD_BASE_EPOCH + 1, status="merged", target=None, target_action=None, successor_id="c2"),
        anchor,
        send_record("s1", THREAD_BASE_EPOCH + 2.5, turn="c2"),
    )
    waiting = await _read(queued=("c2",) if waits_on == "the-queue" else ())

    if waits_on == "intake":
        ended = _client("c2", THREAD_BASE_EPOCH + 2, status="answered", target=("tool", "t"), target_action="started")
        assert await _store().complete_record(ended) == 1
    await seed(_started("s", THREAD_BASE_EPOCH + 3, unseen_pending=list(waiting.waiting)))
    after = await _read()

    assert (_ids(waiting), waiting.waiting, waiting.lines) == ([], ("m1", "c2", "s1"), ())
    assert _ids(after) == ["m1", "c2", "s1"]
    assert ("m1", "user") in [(line.record_id, line.role) for line in after.lines]


@pytest.mark.parametrize("waits_on", ["intake", "the-queue"])
async def test_a_message_overtaken_by_an_overtaken_message_waits_with_the_message_that_ends_the_chain(thread, waits_on):
    last = _intake("c3", THREAD_BASE_EPOCH + 3) if waits_on == "intake" else _before_kind("c3", THREAD_BASE_EPOCH + 3)
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("s1", THREAD_BASE_EPOCH + 1, status="superseded", target=None, target_action=None, successor_id="s2"),
        _client("s2", THREAD_BASE_EPOCH + 2, status="superseded", target=None, target_action=None, successor_id="c3"),
        last,
    )

    unseen = await _read(queued=("c3",) if waits_on == "the-queue" else ())

    assert (_ids(unseen), unseen.waiting) == ([], ("s1", "s2", "c3"))


async def test_a_message_overtaken_by_an_overtaken_message_is_unseen_as_the_one_that_overtook_it(thread):
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _client("s1", THREAD_BASE_EPOCH + 1, status="superseded", target=None, target_action=None, successor_id="s2"),
        _client("s2", THREAD_BASE_EPOCH + 2, status="superseded", target=None, target_action=None, successor_id=OWN),
    )

    assert _ids(await _read()) == ["s1", "s2"]


@pytest.mark.parametrize(
    ("older", "expected"),
    [("ended-before-the-kind", ["a"]), ("started", [])],
)
async def test_an_older_message_that_ends_after_a_newer_one_started_the_session(thread, older, expected):
    # ``b`` started the session before the older ``a`` ended and left ``a`` waiting.
    await seed(
        _started("c0", THREAD_BASE_EPOCH),
        _before_kind("a", THREAD_BASE_EPOCH + 1)
        if older == "ended-before-the-kind"
        else _started("a", THREAD_BASE_EPOCH + 1),
        _started("b", THREAD_BASE_EPOCH + 2, unseen_pending=["a"]),
    )

    assert _ids(await _read()) == expected


# -- whose turn it is -------------------------------------------------------------------------


async def test_a_route_moved_to_the_session_hands_it_another_target_s_whole_thread(thread):
    await seed(
        _client("a0", THREAD_BASE_EPOCH, target=("agent", "prior"), target_action="started"),
        _client("a1", THREAD_BASE_EPOCH + 1, target=("session", OTHER), target_action="started"),
    )

    unseen = await _read()

    assert _ids(unseen) == ["a0", "a1"]
    assert [(line.record_id, line.role) for line in unseen.lines] == [("a0", "user"), ("a1", "user")]


async def test_a_route_moved_back_stops_at_the_session_s_own_last_turn(thread):
    await seed(
        _started("a0", THREAD_BASE_EPOCH, session=OTHER),
        _started("b1", THREAD_BASE_EPOCH + 1),
        _before_kind("b2", THREAD_BASE_EPOCH + 2),
    )

    assert _ids(await _read(session=OTHER)) == ["b1", "b2"]
    assert _ids(await _read()) == ["b2"]


async def test_a_session_s_reply_is_its_own_line_and_another_session_s_unseen(thread):
    await seed(
        _before_kind("c0", THREAD_BASE_EPOCH),
        _operator("done", THREAD_BASE_EPOCH + 1, session=SESSION),
        _before_kind("c2", THREAD_BASE_EPOCH + 2),
    )

    assert _ids(await _read()) == ["c0", "c2"]
    assert _ids(await _read(session=OTHER)) == ["c0", "done", "c2"]


@pytest.mark.parametrize(
    ("m2", "expected_ids", "expected_waiting"),
    [("ended-before-the-kind", ["m2"], ()), ("at-intake", [], ("m2",))],
)
async def test_what_the_started_turn_left_waiting_is_reread_past_the_session_s_reply(
    thread, m2, expected_ids, expected_waiting
):
    await seed(
        _before_kind("m2", THREAD_BASE_EPOCH + 1)
        if m2 == "ended-before-the-kind"
        else _intake("m2", THREAD_BASE_EPOCH + 1),
        _started("p", THREAD_BASE_EPOCH + 2, unseen_pending=["m2"]),
        _operator("late", THREAD_BASE_EPOCH + 3, session=SESSION),
    )

    unseen = await _read()

    assert (_ids(unseen), unseen.waiting) == (expected_ids, expected_waiting)


async def test_another_session_s_started_turn_never_stops_the_session_s_walk(thread):
    await seed(
        _before_kind("c0", THREAD_BASE_EPOCH),
        _started("c1", THREAD_BASE_EPOCH + 1, session=OTHER),
        _before_kind("c2", THREAD_BASE_EPOCH + 2),
    )

    assert _ids(await _read()) == ["c0", "c1", "c2"]


# -- the record fields ----------------------------------------------------------------------


async def test_the_turn_facts_of_a_session_s_message_are_on_the_admin_view_only(thread):
    record = _started("c1", THREAD_BASE_EPOCH + 1, unseen_pending=["c0"])

    view = record.view()

    assert (view["target_action"], view["target_kind"], view["target_name"]) == ("started", "session", SESSION)
    assert view["unseen_pending"] == ["c0"]
    caller = record.caller_view()
    for name in ("target_action", "target_kind", "target_name", "unseen_pending"):
        assert name not in caller


async def test_the_turn_facts_of_a_session_s_message_round_trip_through_the_store(thread):
    await seed(_started("c1", THREAD_BASE_EPOCH + 1, unseen_pending=["c0"]), _intake("c2", THREAD_BASE_EPOCH + 2))

    stamped = await _store().get_record("c1")
    plain = await _store().get_record("c2")

    assert stamped is not None
    assert plain is not None
    assert (stamped.target_action, stamped.target_kind, stamped.target_name, stamped.unseen_pending) == (
        "started",
        "session",
        SESSION,
        ["c0"],
    )
    assert (plain.target_action, plain.target_kind, plain.target_name, plain.unseen_pending) == (None, None, None, None)
