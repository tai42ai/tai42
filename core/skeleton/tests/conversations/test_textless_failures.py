"""A turn whose failure gives no text: the turn's recorded error names the failure's type."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_skeleton.conversations.persons import PersonErasingError
from tai42_skeleton.conversations.turn import (
    answer_media,
    completion_delivery,
    pairing,
    route_identity,
    route_reply,
    session_turn,
    target,
    tool_turn,
)
from tai42_skeleton.conversations.turn.model_call import ModelCallInputError
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome
from tai42_skeleton.interactions.media_claims import MediaRefusedError
from tai42_skeleton.operations.errors import NotFoundError, PermissionDeniedError

from .._textless_errors import textless, textless_errors
from .conftest import FakeChannel, FakeManager, _channel_route, _store, _tool_channel_route, _wire, _wire_tool
from .failing_turns import accept_turn, raising
from .pairing_harness import pairing_channel_route, seed_target_config
from .session_delivery import FakeSessions, accept_message, serve_sessions


def _raising(error: BaseException) -> Any:
    async def raises(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raises


async def _error_of(message_id: str) -> str | None:
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    return record.error


@textless_errors
async def test_a_route_s_bind_that_raises(conversations_env: Any, monkeypatch: pytest.MonkeyPatch, error: Exception):
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda _kw: "unreachable")
    monkeypatch.setattr(route_identity, "check_act", _raising(error))
    assert await _error_of(await accept_turn()) == f"turn error: {type(error).__name__}"


async def test_a_route_s_bind_that_is_refused(conversations_env: Any, monkeypatch: pytest.MonkeyPatch):
    error = textless(PermissionDeniedError)
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda _kw: "unreachable")
    monkeypatch.setattr(route_identity, "check_act", _raising(error))
    assert await _error_of(await accept_turn()) == f"turn denied: {type(error).__name__}"


async def test_a_tool_s_denial(conversations_env: Any, monkeypatch: pytest.MonkeyPatch):
    error = textless(PermissionDeniedError)
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, raising(cast(Any, error)))
    assert await _error_of(await accept_turn()) == f"turn denied: {type(error).__name__}"


async def test_an_input_the_route_cannot_fill(conversations_env: Any, monkeypatch: pytest.MonkeyPatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda _kw: "unreachable")
    monkeypatch.setattr(tool_turn, "model_call_face", _raising(ModelCallInputError()))
    assert await _error_of(await accept_turn()) == "ModelCallInputError"


async def test_a_turn_met_by_its_sender_s_erase(conversations_env: Any, monkeypatch: pytest.MonkeyPatch):
    error = PersonErasingError.__new__(PersonErasingError)
    seed_target_config(conversations_env)
    _wire(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    persons = target.cache.get_conversations_manager().persons
    monkeypatch.setattr(type(persons), "ensure_provisional", _raising(error))
    assert await _error_of(await accept_turn()) == type(error).__name__


@textless_errors
async def test_a_pairing_turn_that_raises(conversations_env: Any, monkeypatch: pytest.MonkeyPatch, error: Exception):
    monkeypatch.setattr(pairing, "reply_text", lambda *args: pytest.fail("no refusal answers it"))
    monkeypatch.setattr(pairing.cache, "get_conversations_manager", lambda: raising(cast(Any, error))(None))
    outcome = await pairing._run_pairing_turn(
        cast(Any, SimpleNamespace(route_name="line-a")),
        cast(Any, None),
        pairing.Redeem("LINK-ABCDEFGH"),
        None,
        pairing_channel_route(),
        (),
    )
    assert isinstance(outcome, _FailedOutcome)
    assert outcome.error == f"pairing turn error: {type(error).__name__}"


@textless_errors
@pytest.mark.parametrize(("reply_expr", "before"), [(None, ""), (".count", "reply_expr error: ")])
async def test_a_reply_s_mapping_that_raises(
    monkeypatch: pytest.MonkeyPatch, error: Exception, reply_expr: str | None, before: str
):
    monkeypatch.setattr(route_reply, "_tool_reply", _raising(error))
    route = _tool_channel_route(reply_expr=reply_expr)
    outcome = await route_reply.mapped_reply(route, "x", turn=None, asks=[], parked=[])
    assert isinstance(outcome, _FailedOutcome)
    assert outcome.error == f"{before}{type(error).__name__}"


@pytest.mark.parametrize("error", [ValueError("no reply"), ValueError()], ids=["with a text", "with none"])
def test_a_resumed_result_s_failure_names_its_type_and_its_text(error: Exception):
    told = "ValueError: no reply" if error.args else "ValueError"
    assert completion_delivery._resumed_tool_failure(error) == f"mapping the resumed tool result failed: {told}"


@pytest.mark.usefixtures("conversations_env")
async def test_a_session_s_refusal_of_the_input(monkeypatch: pytest.MonkeyPatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    serve_sessions(monkeypatch, FakeSessions(delivered=[NotFoundError("")]))
    assert await _error_of(await accept_message()) == "input refused: NotFoundError"


@pytest.mark.usefixtures("conversations_env")
async def test_an_input_s_content_refused(monkeypatch: pytest.MonkeyPatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    serve_sessions(monkeypatch, FakeSessions(delivered=[MediaRefusedError("")]))
    assert await _error_of(await accept_message()) == "input refused: MediaRefusedError"


@textless_errors
@pytest.mark.usefixtures("conversations_env")
async def test_a_session_s_delivery_that_raises(monkeypatch: pytest.MonkeyPatch, error: Exception):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    monkeypatch.setattr(session_turn, "_delivered", _raising(error))
    serve_sessions(monkeypatch, FakeSessions())
    assert await _error_of(await accept_message()) == f"turn error: {type(error).__name__}"


async def test_an_answer_s_media_that_is_refused(monkeypatch: pytest.MonkeyPatch):
    def refusing(media_ids: Any, *, message_id: str, principal: str | None) -> Any:
        raise MediaRefusedError("")

    details: list[str] = []

    async def refused_answer(record: Any, route: Any, detail: str, parts: Any) -> None:
        details.append(detail)

    monkeypatch.setattr(answer_media, "claimed_message_media", refusing)
    monkeypatch.setattr(answer_media, "_refused_answer", refused_answer)
    record = SimpleNamespace(answer_parts=[], message_id="m-1", route_name="line-a")

    async def write(written: Any) -> None:
        return None

    await answer_media.write_answer(cast(Any, record), _tool_channel_route(), write, principal="p-1")
    assert details == ["MediaRefusedError"]
