"""The call chain and run-delivery wiring on the skeleton side.

``run_tool``/``dispatch_scope`` forward the ``continues_chain`` seam keyword into the
call frame (SET branch); an async park records its ``asked_by`` as the live chain
WITHOUT the ask-performing frame; and the continuation runners pass the origin chain
on the one re-entry dispatch — from ``request.asked_by`` (detached) and ``due.asked_by``
(reaper redelivery) alike.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    AnswerMismatchPolicy,
    CallerAskLanding,
    InteractionRequest,
    InteractionResponse,
)
from tai42_contract.tools import current_call_chain, tool_call_frame

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP

from tests._fakes.undeclared_tool import declares_no_run_kind, declares_no_turn_timeout

from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions.ask.park import AsyncParkBinding
from tai42_skeleton.interactions.ask.persist import build_request
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.interactions.store import ContinuationDue, records
from tai42_skeleton.tools.dispatch_scope import dispatch_scope

from .._interactions_store import configure_interactions_store
from ._continuation_support import await_continuation_tasks, make_captured, make_wired

pytestmark = pytest.mark.usefixtures("door_context")


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def captured(monkeypatch):
    return make_captured(monkeypatch)


def _window() -> DeadlineWindow:
    now = datetime.now(UTC)
    return DeadlineWindow(budget=60.0, created_at=now, timeout_at=now + timedelta(seconds=60), deadline=0.0)


def test_build_request_records_the_chain_without_the_ask_frame() -> None:
    # The ask runs as the innermost tool dispatch; its own frame is dropped from
    # ``asked_by`` so a resume never re-adds it.
    with tool_call_frame("main"), tool_call_frame("sub"), tool_call_frame("ask"):
        assert current_call_chain() == ("main", "sub", "ask")
        request = build_request(
            interaction_id="i1",
            group="g1",
            question="?",
            fmt=AnswerFormat.TEXT,
            format_payload=None,
            reaction_tool=None,
            on_mismatch=AnswerMismatchPolicy.RETRY,
            reply_to="reply:i1",
            window=_window(),
            sensitive=False,
            channel=None,
            recipient=None,
            addressee=None,
            stored_media=None,
            park_binding=AsyncParkBinding(),
            mode="sync",
            expiry_at=None,
            to="user",
            payload=None,
            on_expiry="kill",
        )
    assert request.asked_by == ["main", "sub"]


def test_build_request_outside_any_frame_records_an_empty_chain() -> None:
    request = build_request(
        interaction_id="i2",
        group="g1",
        question="?",
        fmt=AnswerFormat.TEXT,
        format_payload=None,
        reaction_tool=None,
        on_mismatch=AnswerMismatchPolicy.RETRY,
        reply_to="reply:i2",
        window=_window(),
        sensitive=False,
        channel=None,
        recipient=None,
        addressee=None,
        stored_media=None,
        park_binding=AsyncParkBinding(),
        mode="sync",
        expiry_at=None,
        to="user",
        payload=None,
        on_expiry="kill",
    )
    assert request.asked_by == []


async def test_dispatch_scope_forwards_continues_chain_to_the_frame() -> None:
    # ``continues_chain`` takes the SET branch: the restored chain becomes the call
    # chain and ``key`` is NOT pushed.
    fake_app = cast(
        "TaiMCP",
        SimpleNamespace(
            preset_manager=SimpleNamespace(is_registered=lambda _key: False, active_version=lambda _key: None)
        ),
    )
    async with dispatch_scope(
        fake_app,
        "resume_tool",
        run_kind=declares_no_run_kind,
        declared_turn_timeout=declares_no_turn_timeout,
        continues_chain=["main", "sub"],
    ):
        assert current_call_chain() == ("main", "sub")
    # Without the keyword the frame PUSHES ``key``.
    async with dispatch_scope(
        fake_app, "plain_tool", run_kind=declares_no_run_kind, declared_turn_timeout=declares_no_turn_timeout
    ):
        assert current_call_chain() == ("plain_tool",)
    assert current_call_chain() == ()


async def test_run_continuation_passes_the_chain_as_continues_chain(monkeypatch):
    # The detached resume re-enters through ``run_tool`` with the parked run's chain as
    # ``continues_chain`` — so the resumed run restores that chain and the continuation
    # tool's own name is not pushed.
    from tai42_contract.app import tai42_app

    seen: dict[str, object] = {}

    class _Tools:
        async def run_tool(self, key, arguments, *, offload_sync=False, continues_chain=None):
            seen["key"] = key
            seen["continues_chain"] = continues_chain
            return None

    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=_Tools()))

    await continuation_module._run_continuation(
        "resume_tool",
        "iid-1",
        {"a": 1},
        ("main", "sub"),
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
    )
    assert seen["key"] == "resume_tool"
    assert seen["continues_chain"] == ("main", "sub")


async def test_dispatch_continuation_forwards_request_asked_by(wired, captured):
    # The async request's ``asked_by`` reaches the detached ``_run_continuation``.
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="dc1",
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("dc1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(seconds=60),
        asked_by=["main", "sub"],
    )
    continuation_dispatch_module.dispatch_continuation(
        wired.store,
        request,
        "fp-1",
        InteractionResponse(
            interaction_id=request.interaction_id, answer="go", answered_by="u-1", answered_at=datetime.now(UTC)
        ),
    )
    await await_continuation_tasks()
    assert len(captured) == 1
    assert captured[0]["park_asked_by"] == ["main", "sub"]


async def test_redeliver_continuation_forwards_due_asked_by(wired, captured):
    # The reaper redelivery path reads the chain off the durable due-record.
    due = ContinuationDue(
        interaction_id="rd1",
        tool="resume_tool",
        identity="svc-key",
        fingerprint="fp-1",
        answer="go",
        answered_by="alice",
        attempts=1,
        deadline_ms=0,
        asked_by=["main", "sub"],
    )
    continuation_dispatch_module.redeliver_continuation(wired.store, due)
    await await_continuation_tasks()
    assert len(captured) == 1
    assert captured[0]["park_asked_by"] == ["main", "sub"]


async def test_dispatch_continuation_forwards_request_caller_ask_landing(wired, captured):
    # The door's caller-ask landing on the async request reaches the detached ``_run_continuation``,
    # which re-declares it around the resume drive — so a re-ask during the resume is judged by the
    # SAME door declaration the first ask was.
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="dl1",
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("dl1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(seconds=60),
        caller_ask_landing=CallerAskLanding(can_land=True, label="chat"),
    )
    continuation_dispatch_module.dispatch_continuation(
        wired.store,
        request,
        "fp-1",
        InteractionResponse(
            interaction_id=request.interaction_id, answer="go", answered_by="u-1", answered_at=datetime.now(UTC)
        ),
    )
    await await_continuation_tasks()
    assert len(captured) == 1
    assert captured[0]["caller_ask_landing"] == CallerAskLanding(can_land=True, label="chat")


async def test_redeliver_continuation_forwards_due_caller_ask_landing(wired, captured):
    # The reaper redelivery path reads the landing off the durable due-record.
    due = ContinuationDue(
        interaction_id="rl1",
        tool="resume_tool",
        identity="svc-key",
        fingerprint="fp-1",
        answer="go",
        answered_by="alice",
        attempts=1,
        deadline_ms=0,
        caller_ask_landing=CallerAskLanding(can_land=True, label="chat"),
    )
    continuation_dispatch_module.redeliver_continuation(wired.store, due)
    await await_continuation_tasks()
    assert len(captured) == 1
    assert captured[0]["caller_ask_landing"] == CallerAskLanding(can_land=True, label="chat")


def test_continuation_due_mapping_carries_caller_ask_landing_only_when_present() -> None:
    landing = CallerAskLanding(can_land=True, label="chat").model_dump_json()
    with_landing = records._continuation_due_mapping(
        "resume_tool", "svc-key", "fp-1", "go", None, None, None, None, landing, answered_by="alice", deadline_ms=0
    )
    assert with_landing["caller_ask_landing"] == landing
    # An omitted landing adds no field (the record stays minimal).
    without = records._continuation_due_mapping(
        "resume_tool", "svc-key", "fp-1", "go", answered_by="alice", deadline_ms=0
    )
    assert "caller_ask_landing" not in without


def test_async_request_round_trips_caller_ask_landing_on_the_model() -> None:
    # The landing survives the durable whole-request JSON round-trip, so the resume re-establishes it.
    now = datetime.now(UTC)
    original = InteractionRequest(
        interaction_id="rtl1",
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to="reply:rtl1",
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        caller_ask_landing=CallerAskLanding(can_land=False, label="chat"),
    )
    restored = InteractionRequest.model_validate_json(original.model_dump_json())
    assert restored.caller_ask_landing == CallerAskLanding(can_land=False, label="chat")


def test_continuation_due_mapping_carries_asked_by_only_when_present() -> None:
    with_chain = records._continuation_due_mapping(
        "resume_tool", "svc-key", "fp-1", "go", None, ["main", "sub"], answered_by="alice", deadline_ms=0
    )
    assert json.loads(with_chain["asked_by"]) == ["main", "sub"]
    # An empty / omitted chain adds no field (the record stays minimal).
    without = records._continuation_due_mapping(
        "resume_tool", "svc-key", "fp-1", "go", answered_by="alice", deadline_ms=0
    )
    assert "asked_by" not in without
    empty = records._continuation_due_mapping(
        "resume_tool", "svc-key", "fp-1", "go", None, [], answered_by="alice", deadline_ms=0
    )
    assert "asked_by" not in empty


def test_continuation_due_defaults_to_an_empty_chain() -> None:
    due = ContinuationDue(
        interaction_id="x",
        tool="t",
        identity="i",
        fingerprint="f",
        answered_by="alice",
        answer=None,
        attempts=0,
        deadline_ms=0,
    )
    assert due.asked_by == []


def test_async_request_round_trips_asked_by_on_the_model() -> None:
    # The field survives model serialization (durable JSON round-trip).
    now = datetime.now(UTC)
    original = InteractionRequest(
        interaction_id="rt1",
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to="reply:rt1",
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        asked_by=["a", "b"],
    )
    restored = InteractionRequest.model_validate_json(original.model_dump_json())
    assert restored.asked_by == ["a", "b"]
