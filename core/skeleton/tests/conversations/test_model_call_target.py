"""A route's model-call target: the arguments the route fills on it and the hand-over of the turn's lines.

A tool target whose tool declares the run kind ``model-call`` takes, of its exposed arguments, those the model call's
face declares: with no start program ``{input: {text, attachments, unseen}}``, and ``thread``, the address's thread,
written after the start program and the binding. Its lines are stamped handed on the route's record of the message
right before the dispatch; the stamp stands only where the call marked the turn's hand-over receipt, else the lines
and the message are owed to the next turn.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversations import (
    AnswerPart,
    ChannelConversationRoute,
    OverlapPolicy,
    current_conversation_turn,
    current_hand_over_receipt,
)
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_contract.presets import PresetBody
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolRunKind
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, park_until, poll_until

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import target_validators
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.mode import ConversationModeStore
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, MemoryAppended
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.conversations.turn.model_call import THREAD_OWNED_REFUSAL
from tai42_skeleton.conversations.turn.operator_send import operator_send
from tai42_skeleton.conversations.turn.route_identity import route_turn_principal
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.content import refuse_unseen_line
from tai42_skeleton.operations.model_call.input import UnseenLine
from tai42_skeleton.operations.model_call.names import MODEL_CALL_TOOL, stored_thread_name
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.tools import door_run as door_run_module

from .conftest import (
    DeclaresNoRunKind,
    EchoTool,
    FakeChannel,
    FakeManager,
    _settle,
    _store,
    _wire,
    media_meta_on_fakeredis,
    put_media_meta,
    record_is,
    serve_tool,
)
from .thread_records import THREAD_BASE_EPOCH, client_record, seed

_OUR = "+15550001111"
_ADDR = "+15550002222"
_THREAD = f"bridge:model-line:{_ADDR}"
_TARGET = "model-call"
_PHOTO_ID = "p" * 43
_PHOTO = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{_PHOTO_ID}")
_DOC_ID = "d" * 43
_DOC = MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{_DOC_ID}", filename="notes.pdf")

Step = Callable[[], Awaitable[str | None]]


async def _answers() -> str:
    _mark()
    return "answered"


async def _ends_on_a_stop_tool() -> None:
    _mark()


async def _fails_before_its_write() -> str:
    raise RuntimeError("the model call failed before its write")


async def _refused_before_its_write() -> str:
    raise PermissionDeniedError("the model call refused the input")


async def _marks_then_fails() -> str:
    _mark()
    raise RuntimeError("the model call failed after its write")


def _mark() -> None:
    receipt = current_hand_over_receipt()
    assert receipt is not None
    receipt.mark()


class _ModelCall(DeclaresNoRunKind):
    """A tool declaring the run kind ``model-call``, exposing ``exposes``; each dispatch runs the next of ``steps``.

    ``calls`` holds each dispatch's arguments, ``owned`` the arguments the route owns on it, and ``at_dispatch`` the
    route's record of the turn's message as the dispatch reads it.
    """

    def __init__(self, *steps: Step, exposes: Sequence[str] = ("input", "thread")) -> None:
        self.calls: list[dict[str, Any]] = []
        self.owned: list[dict[str, Any] | None] = []
        self.at_dispatch: list[ConversationRecord] = []
        self._steps = list(steps)
        self._properties = {name: {} for name in exposes}

    async def run_kind(self, key: str) -> ToolRunKind:
        return "model-call"

    async def get_tool(self, key: str) -> SimpleNamespace:
        return SimpleNamespace(parameters={"type": "object", "properties": self._properties})

    async def run_tool(
        self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None
    ) -> str | None:
        turn = current_conversation_turn()
        assert turn is not None
        record = await _store().get_record(turn.message_id)
        assert record is not None
        self.at_dispatch.append(record)
        self.calls.append(dict(arguments))
        owned = door_run_module._door_arguments.get()
        self.owned.append(dict(owned) if owned is not None else None)
        step = self._steps.pop(0) if self._steps else _answers
        return await step()


class _MediaChannel(FakeChannel):
    """A channel that sends files."""

    supports_media_notifications = True


def _route(*, start_expr: str | None = None, overlap: OverlapPolicy | None = None) -> ChannelConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name="model-line",
        door="channel:twilio",
        target_kind="tool",
        target_name=_TARGET,
        start_expr=TemplatedText(content=start_expr) if start_expr is not None else None,
        runs_as="svc",
        our_identity=_OUR,
        runs_as_fingerprint="fp-1",
        overlap=overlap or OverlapPolicy(),
    )


def _serve(
    monkeypatch: pytest.MonkeyPatch, tools: DeclaresNoRunKind, route: ChannelConversationRoute | None = None
) -> None:
    _wire(monkeypatch, FakeManager(route or _route()), FakeChannel())
    serve_tool(monkeypatch, tools)


async def _accept(text: str, pid: str, *, attachments: list[MediaItem] | None = None) -> str:
    return await turn_module.accept(
        "twilio",
        _OUR,
        _ADDR,
        _ADDR,
        text,
        pid,
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=attachments,
    )


async def _turn(text: str, pid: str) -> ConversationRecord:
    message_id = await _accept(text, pid)
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


def _lines(call: dict[str, Any]) -> list[tuple[str, str]]:
    return [(line["role"], line["content"]) for line in call["input"]["unseen"]]


async def test_with_no_start_program_the_model_call_takes_the_default_input_and_the_address_thread(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    _serve(monkeypatch, tools)

    record = await _turn("hi", "P1")

    assert tools.calls == [{"input": {"text": "hi", "attachments": [], "unseen": []}}]
    assert tools.owned == [{"thread": _THREAD}]
    assert record.answer == "answered"


@pytest.mark.parametrize("baked", [None, "kept"], ids=["the deployment's store", "a baked store"])
async def test_the_thread_s_memory_is_recorded_on_the_store_its_turn_runs_on_before_the_dispatch(
    conversations_env, monkeypatch, baked
):
    conversations_env.seed_route("model-line")
    at_dispatch: list[list[tuple[str, str]]] = []

    async def _reads_the_record() -> str:
        at_dispatch.append(await _store().thread_memories(_THREAD))
        return await _answers()

    async def _body(_store: PresetStoreView, name: str) -> PresetBody:
        return PresetBody(base_tool=MODEL_CALL_TOOL, description="d", fixed_kwargs={"checkpoint_provider": baked})

    if baked is not None:
        monkeypatch.setattr(target_validators, "component_store_configured", lambda _component: True)
        monkeypatch.setattr(PresetStoreView, "get_active_body", _body)
    _serve(monkeypatch, _ModelCall(_reads_the_record, _reads_the_record))

    await _turn("hi", "P1")
    await _turn("again", "P2")

    provider = baked or thread_store.llm_provider_settings().checkpoint
    recorded = [(provider, stored_thread_name(route_turn_principal(_route()), _THREAD))]
    assert at_dispatch == [recorded, recorded]


async def test_a_turn_whose_memory_cannot_be_recorded_fails_before_its_dispatch_and_owes_its_lines(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    _serve(monkeypatch, tools)
    add = ConversationRecordStore.add_thread_memory

    async def _unreachable(*_args: Any) -> None:
        raise ConnectionError("the conversations store is unreachable")

    monkeypatch.setattr(ConversationRecordStore, "add_thread_memory", _unreachable)
    failed = await _turn("first", "P1")
    assert tools.calls == []
    assert failed.answer_status == "error"
    assert failed.error == "turn error: the conversations store is unreachable"
    assert failed.target_action == "none"
    assert failed.memory_appended is None

    monkeypatch.setattr(ConversationRecordStore, "add_thread_memory", add)
    await _turn("second", "P2")

    assert _lines(tools.calls[0]) == [("user", "first"), ("assistant", failed.answer)]


async def test_the_lines_are_stamped_before_the_dispatch_and_stand_where_the_call_marked_its_receipt(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(_fails_before_its_write, _answers, _answers)
    _serve(monkeypatch, tools)

    failed = await _turn("first", "P1")
    handed = await _turn("second", "P2")
    await _turn("third", "P3")

    assert _lines(tools.calls[1]) == [("user", "first"), ("assistant", failed.answer)]
    at_dispatch = tools.at_dispatch[1]
    assert (at_dispatch.target_action, at_dispatch.target_kind, at_dispatch.target_name) == ("started", "tool", _TARGET)
    assert at_dispatch.memory_appended == MemoryAppended(
        target_kind="tool", target_name=_TARGET, lines={failed.message_id: ["user", "assistant"]}
    )
    assert handed.target_action == "started"
    assert handed.memory_appended == at_dispatch.memory_appended
    assert _lines(tools.calls[2]) == []


async def test_a_missed_line_s_file_no_longer_held_is_left_out_of_the_model_call_s_unseen_logged(
    conversations_env, monkeypatch, caplog
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(_fails_before_its_write, _answers)
    _serve(monkeypatch, tools)

    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())
        await put_media_meta(store, _DOC_ID, pending=False, bound_record_id="m1", expiry_at=time.time() + 1000)
        first = await _accept("first", "P1", attachments=[_PHOTO, _DOC])
        await _settle()
        with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
            await _turn("second", "P2")

    assert tools.calls[1]["input"]["unseen"][0] == {"role": "user", "content": "first", "attachments": [_DOC_ID]}
    assert f"a file of record {first} is no longer held; it is left out of its line" in caplog.text


async def test_an_operator_s_file_sent_in_a_manual_period_reaches_the_next_model_call_with_its_line(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    route = _route()
    _wire(monkeypatch, FakeManager(route), _MediaChannel())
    serve_tool(monkeypatch, tools)
    modes = ConversationModeStore(ConversationsSettings())

    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())
        await put_media_meta(store, _DOC_ID, pending=False, bound_record_id="m1", expiry_at=time.time() + 1000)
        await modes.set_mode(_THREAD, "manual")
        await operator_send(
            route=route,
            thread_id=_THREAD,
            client_address=_ADDR,
            text="here is the file",
            operator_principal="operator-1",
            media=[_DOC],
        )
        await _settle()
        await modes.set_mode(_THREAD, "agent")
        await _turn("thanks", "P1")

    assert tools.calls[0]["input"]["unseen"] == [
        {"role": "assistant", "content": "here is the file", "attachments": [_DOC_ID]}
    ]


def _file_alone_by_another_target() -> ConversationRecord:
    """The message another target answered on the thread with :data:`_PHOTO` and no text."""
    return client_record(
        "c1",
        THREAD_BASE_EPOCH,
        status="answered",
        target=("tool", "other"),
        target_action="started",
        route_name="model-line",
        thread_id=_THREAD,
        answer="",
        answer_parts=[AnswerPart(media=[_PHOTO])],
    )


@pytest.mark.parametrize("held", [True, False], ids=["held", "gone"])
async def test_another_target_s_answer_of_a_file_alone_is_a_line_of_the_next_model_call_while_it_is_held(
    conversations_env, monkeypatch, caplog, held
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    _serve(monkeypatch, tools)

    async with media_meta_on_fakeredis(monkeypatch):
        if held:
            store = InboundMediaMetaStore(ConversationsSettings())
            await put_media_meta(store, _PHOTO_ID, pending=False, bound_record_id="c1", expiry_at=time.time() + 1000)
        await seed(_file_alone_by_another_target())
        with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
            answered = await _turn("what was it?", "P1")
            await _turn("and now?", "P2")

    said = {"role": "user", "content": "text c1", "attachments": []}
    file_line = {"role": "assistant", "content": "", "attachments": [_PHOTO_ID]}
    assert [call["input"]["unseen"] for call in tools.calls] == [[said, file_line] if held else [said], []]
    for index, line in enumerate(tools.calls[0]["input"]["unseen"]):
        refuse_unseen_line(index, UnseenLine.model_validate(line))
    assert answered.answer == "answered"
    assert caplog.text.count("the assistant line of record c1 has no text and no file left") == (0 if held else 1)


async def test_a_line_left_with_nothing_is_not_met_again_after_a_turn_that_failed_once_handed(
    conversations_env, monkeypatch, caplog
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(_marks_then_fails, _answers)
    _serve(monkeypatch, tools)

    async with media_meta_on_fakeredis(monkeypatch):
        await seed(_file_alone_by_another_target())
        with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
            await _turn("what was it?", "P1")
            await _turn("and now?", "P2")

    assert _lines(tools.calls[0]) == [("user", "text c1")]
    assert ("user", "text c1") not in _lines(tools.calls[1])
    assert caplog.text.count("the assistant line of record c1 has no text and no file left") == 1


@pytest.mark.parametrize("ending", [_fails_before_its_write, _refused_before_its_write], ids=["a failure", "a refusal"])
async def test_a_dispatch_that_ends_before_its_write_takes_the_stamp_back(conversations_env, monkeypatch, ending):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(_fails_before_its_write, ending, _answers)
    _serve(monkeypatch, tools)

    failed = await _turn("first", "P1")
    unhanded = await _turn("second", "P2")
    await _turn("third", "P3")

    assert tools.at_dispatch[1].target_action == "started"
    assert unhanded.target_action == "none"
    assert unhanded.memory_appended is None
    assert _lines(tools.calls[2]) == [
        ("user", "first"),
        ("assistant", failed.answer),
        ("user", "second"),
        ("assistant", unhanded.answer),
    ]


async def test_a_dispatch_that_fails_after_its_write_keeps_the_stamp(conversations_env, monkeypatch):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(_fails_before_its_write, _marks_then_fails, _answers)
    _serve(monkeypatch, tools)

    await _turn("first", "P1")
    handed = await _turn("second", "P2")
    await _turn("third", "P3")

    assert handed.answer_status == "error"
    assert handed.target_action == "started"
    assert _lines(tools.calls[2]) == [("assistant", handed.answer)]


class _HeldModelCall(_ModelCall):
    """A model call whose second dispatch holds until a newer message stops it, marking its receipt first or not."""

    def __init__(self, *, marks: bool) -> None:
        self.entered = asyncio.Event()
        self._marks = marks
        super().__init__(_fails_before_its_write, self._held)

    async def _held(self) -> str:
        if self._marks:
            _mark()
        self.entered.set()
        await park_until(asyncio.Event())
        return "never"


async def _stop_the_second_by_a_third(
    conversations_env, monkeypatch, tools: _HeldModelCall, overlap: OverlapPolicy
) -> tuple[ConversationRecord, ConversationRecord]:
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    conversations_env.seed_route("model-line")
    _serve(monkeypatch, tools, _route(overlap=overlap))

    failed = await _turn("first", "P1")
    stopped = await _accept("second", "P2")
    await asyncio.wait_for(tools.entered.wait(), WAIT_TIMEOUT_S)
    await _accept("third", "P3")
    await poll_until(lambda: record_is(stopped, DeliveryStatus.SUPERSEDED))
    await _settle()

    record = await _store().get_record(stopped)
    assert record is not None
    return failed, record


async def test_a_stop_by_a_newer_message_before_the_write_hands_the_lines_and_the_message_to_the_next_turn(
    conversations_env, monkeypatch
):
    tools = _HeldModelCall(marks=False)
    failed, stopped = await _stop_the_second_by_a_third(
        conversations_env, monkeypatch, tools, OverlapPolicy(running="cancel", deliver="all")
    )

    assert stopped.memory_appended is None
    assert _lines(tools.calls[2]) == [("user", "first"), ("assistant", failed.answer)]
    assert tools.calls[2]["input"]["text"] == "second\n\nthird"


async def test_a_stop_by_a_newer_message_before_the_write_under_deliver_one_hands_the_message_as_a_line_once(
    conversations_env, monkeypatch
):
    tools = _HeldModelCall(marks=False)
    failed, stopped = await _stop_the_second_by_a_third(
        conversations_env, monkeypatch, tools, OverlapPolicy(running="cancel")
    )
    await _turn("fourth", "P4")

    assert stopped.memory_appended is None
    assert _lines(tools.calls[2]) == [("user", "first"), ("assistant", failed.answer), ("user", "second")]
    assert tools.calls[2]["input"]["text"] == "third"
    assert ("user", "second") not in _lines(tools.calls[3])


@pytest.mark.parametrize("deliver", ["one", "all"])
async def test_a_stop_by_a_newer_message_after_the_write_keeps_the_stamp_and_hands_the_message_once(
    conversations_env, monkeypatch, deliver
):
    tools = _HeldModelCall(marks=True)
    _, stopped = await _stop_the_second_by_a_third(
        conversations_env, monkeypatch, tools, OverlapPolicy(running="cancel", deliver=deliver)
    )

    assert stopped.memory_appended is not None
    assert _lines(tools.calls[2]) == []
    assert tools.calls[2]["input"]["text"] == "third"


async def test_a_start_program_setting_thread_fails_the_turn_where_the_target_exposes_it(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    _serve(monkeypatch, tools, _route(start_expr='{input: {text: .message}, thread: "mine"}'))

    record = await _turn("hi", "P1")

    assert tools.calls == []
    assert record.answer_status == "error"
    assert record.error == THREAD_OWNED_REFUSAL
    assert record.target_action == "none"
    assert record.memory_appended is None


async def test_a_target_baking_thread_takes_none_from_the_route_and_the_program_s_thread(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(exposes=("input",))
    _serve(monkeypatch, tools, _route(start_expr='{input: {text: .message}, thread: "mine"}'))

    await _turn("hi", "P1")

    assert tools.calls == [{"input": {"text": "hi"}, "thread": "mine"}]
    assert tools.owned == [{}]
    assert await _store().thread_memories(_THREAD) == []


async def test_a_target_with_an_input_map_is_handed_what_the_start_program_builds(conversations_env, monkeypatch):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(exposes=("question",))
    _serve(monkeypatch, tools, _route(start_expr="{question: .message}"))

    record = await _turn("hi", "P1")

    assert tools.calls == [{"question": "hi"}]
    assert tools.owned == [{}]
    assert record.target_action == "started"


async def test_a_model_call_that_ended_on_a_stop_tool_delivers_nothing(conversations_env, monkeypatch):
    conversations_env.seed_route("model-line")
    tools = _ModelCall(_ends_on_a_stop_tool)
    _serve(monkeypatch, tools, _route())

    record = await _turn("hi", "P1")

    assert len(tools.calls) == 1
    assert record.answer_status != "error"
    assert record.delivery_status is DeliveryStatus.SILENT


async def test_a_start_program_building_nothing_dispatches_and_stamps_nothing(conversations_env, monkeypatch):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    _serve(monkeypatch, tools, _route(start_expr="null"))

    record = await _turn("hi", "P1")

    assert tools.calls == []
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.target_action == "none"
    assert record.memory_appended is None
    assert await _store().thread_memories(_THREAD) == []


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_a_gathered_turn_hands_the_model_call_every_message_s_text_and_files_in_order(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("model-line")
    tools = _ModelCall()
    _serve(monkeypatch, tools, _route(overlap=OverlapPolicy(deliver="all", settle_seconds=1)))

    await _accept("one", "P1")
    await asyncio.sleep(0.2)
    await _accept("[photo]", "P2", attachments=[_PHOTO])
    await _settle()

    assert tools.calls == [{"input": {"text": "one\n\n[photo]", "attachments": [_PHOTO_ID], "unseen": []}}]


# -- the cost: the stamp a model call's turn writes ------------------------------------------------


class _StampWrites:
    """The route-record store's stamp writes and take-backs a turn makes, counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stamps = self.take_backs = 0
        mark, take_back = ConversationRecordStore.mark_turn_handed, ConversationRecordStore.take_back_turn_handed

        async def counted_mark(this: ConversationRecordStore, *args: Any, **kwargs: Any) -> None:
            self.stamps += 1
            await mark(this, *args, **kwargs)

        async def counted_take_back(this: ConversationRecordStore, *args: Any, **kwargs: Any) -> bool:
            self.take_backs += 1
            return await take_back(this, *args, **kwargs)

        monkeypatch.setattr(ConversationRecordStore, "mark_turn_handed", counted_mark)
        monkeypatch.setattr(ConversationRecordStore, "take_back_turn_handed", counted_take_back)


@pytest.mark.parametrize(
    ("tools", "writes"),
    [
        pytest.param(EchoTool, (0, 0), id="a tool"),
        pytest.param(lambda: _ModelCall(_answers), (1, 0), id="a model call"),
        pytest.param(lambda: _ModelCall(_fails_before_its_write), (1, 1), id="a model call failing before its write"),
    ],
)
async def test_a_model_call_s_turn_writes_its_lines_stamp_once_more_than_a_tool_s(
    conversations_env, monkeypatch, tools, writes
):
    conversations_env.seed_route("model-line")
    _serve(monkeypatch, tools())
    counted = _StampWrites(monkeypatch)

    await _turn("hi", "P1")

    assert (counted.stamps, counted.take_backs) == writes
