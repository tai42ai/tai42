"""The ``interactions_reaction_failed`` platform event: a form's program that fails is told at the one reaction
chokepoint, once per program per window over every worker, and never with a value a person typed."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    FormReactionClosedError,
    FormReactionHandlerError,
    FormReactionRequestError,
    InteractionRequest,
)

from tai42_skeleton.hooks import cache as hooks_cache
from tai42_skeleton.interactions import InteractionStore, continuation_frame, reaction_failed
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions.reaction import SubmittedCheckRejectedError, enforce_submitted_check, react
from tai42_skeleton.interactions.settings import InteractionsSettings

from .._fakes.hooks_manager import FailingHooksManager, RecordingHooksManager
from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_no_identity

_TOPIC = "interactions_reaction_failed"
_TYPED = "typed-by-a-person"
_PAYLOAD = {
    "schema": {"type": "object", "properties": {"name": {"type": "string"}, "n": {"type": "integer"}}},
    "reactions": {"field_changed": ["name"], "submitted": True},
}
_CHANGED = {"kind": "field_changed", "field": "name"}


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> RecordingHooksManager:
    manager = RecordingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    return manager


@pytest.fixture
def forms(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    for module in (reaction_module, reaction_failed):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    store = InteractionStore(settings.key_prefix)

    async def opened(interaction_id: str, *, program: str = "react_tool") -> None:
        now = datetime.now(UTC)
        until = now + timedelta(hours=1)
        request = InteractionRequest(
            interaction_id=interaction_id,
            group_id="rg",
            question="?",
            answer_format=AnswerFormat.FORM,
            format_payload=_PAYLOAD,
            reply_to=store.reply_key(interaction_id),
            created_at=now,
            timeout_at=until,
            mode="async",
            continuation_tool="resume",
            continuation_identity="svc-key",
            expiry_at=until,
            reaction_tool=program,
        )
        await store.add(fake_redis, request, idle_ttl=86400)

    def program(run: Any) -> None:
        async def run_tool(tool: str, args: dict[str, Any], continues_chain: Any = None) -> Any:
            return await run(args)

        monkeypatch.setattr(reaction_module, "tai42_app", SimpleNamespace(tools=SimpleNamespace(run_tool=run_tool)))

    return SimpleNamespace(opened=opened, program=program, settings=settings, redis=fake_redis)


async def _raises(args: dict[str, Any]) -> Any:
    raise RuntimeError(f"cannot read {args['values']}")


async def _never_ends(args: dict[str, Any]) -> Any:
    await asyncio.sleep(30)


async def _misfits(args: dict[str, Any]) -> Any:
    return {"values": {"n": args["values"]["name"]}}


async def _fails(interaction_id: str = "r1") -> None:
    with pytest.raises(FormReactionHandlerError):
        await react(interaction_id, _CHANGED, {"name": _TYPED}, locale=None)


def _told(hooks: RecordingHooksManager) -> list[dict[str, Any]]:
    assert {event.topic for event in hooks.events} <= {_TOPIC}
    return [event.payload for event in hooks.events]


@pytest.mark.parametrize(
    ("run", "kind"), [(_raises, "failed"), (_never_ends, "timed_out"), (_misfits, "invalid_update")]
)
async def test_a_failed_reaction_is_told_with_its_kind_and_no_typed_value(forms, hooks, monkeypatch, run, kind):
    monkeypatch.setattr(forms.settings, "reaction_deadline_seconds", 0.05)
    await forms.opened("r1")
    forms.program(run)

    await _fails()

    assert _told(hooks) == [
        {"reaction_tool": "react_tool", "interaction_id": "r1", "trigger": "field_changed", "failure_kind": kind}
    ]
    assert _TYPED not in json.dumps(_told(hooks))


async def test_a_failed_check_at_submit_is_told(forms, hooks):
    await forms.opened("r1")
    forms.program(_raises)

    with pytest.raises(FormReactionHandlerError):
        await enforce_submitted_check("r1", AnswerFormat.FORM, _PAYLOAD, {"name": _TYPED})

    assert [(told["trigger"], told["failure_kind"]) for told in _told(hooks)] == [("submitted", "failed")]


async def test_a_program_that_works_a_declined_answer_and_a_refused_request_tell_nothing(forms, hooks):
    async def declines(args: dict[str, Any]) -> Any:
        return {"errors": {"name": "taken"}}

    await forms.opened("r1")
    forms.program(declines)

    assert await react("r1", _CHANGED, {"name": _TYPED}, locale=None) == {"errors": {"name": "taken"}}
    with pytest.raises(SubmittedCheckRejectedError):
        await enforce_submitted_check("r1", AnswerFormat.FORM, _PAYLOAD, {"name": _TYPED})
    with pytest.raises(FormReactionRequestError):
        await react("r1", _CHANGED, {"n": _TYPED}, locale=None)
    with pytest.raises(FormReactionClosedError):
        await react("gone", _CHANGED, {"name": _TYPED}, locale=None)
    assert _told(hooks) == []


async def test_a_broken_program_is_told_once_in_a_window_whatever_form_it_fails_on(forms, hooks):
    await forms.opened("r1")
    await forms.opened("r2")
    await forms.opened("r3", program="other_tool")
    forms.program(_raises)

    await _fails("r1")
    await _fails("r1")
    await _fails("r2")
    await _fails("r3")
    assert [told["interaction_id"] for told in _told(hooks)] == ["r1", "r3"]

    forms.redis.advance(reaction_failed.REACTION_FAILED_WINDOW_SECONDS + 1)
    await _fails("r2")
    assert [told["interaction_id"] for told in _told(hooks)] == ["r1", "r3", "r2"]


async def test_a_program_that_fails_in_another_way_is_told_within_the_window(forms, hooks):
    await forms.opened("r1")
    for run in (_raises, _misfits, _raises, _misfits):
        forms.program(run)
        await _fails()
    assert [told["failure_kind"] for told in _told(hooks)] == ["failed", "invalid_update"]


async def test_failures_at_the_same_time_are_told_once(forms, hooks):
    await forms.opened("r1")
    forms.program(_raises)
    await asyncio.gather(*(_fails() for _ in range(5)))
    assert len(_told(hooks)) == 1


async def test_a_hooks_manager_that_fails_leaves_the_door_its_error(forms, monkeypatch):
    manager = FailingHooksManager()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    await forms.opened("r1")
    forms.program(_raises)
    with pytest.raises(FormReactionHandlerError, match="'react_tool' failed"):
        await react("r1", _CHANGED, {"name": _TYPED}, locale=None)
    assert manager.topics == [_TOPIC]


async def test_a_store_that_cannot_mark_the_window_leaves_the_door_its_error_and_tells_nothing(
    forms, hooks, monkeypatch, caplog
):
    async def unreachable(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("the store went away")

    await forms.opened("r1")
    forms.program(_raises)
    monkeypatch.setattr(forms.redis, "set", unreachable)
    with caplog.at_level(logging.WARNING), pytest.raises(FormReactionHandlerError, match="'react_tool' failed"):
        await react("r1", _CHANGED, {"name": _TYPED}, locale=None)
    assert _told(hooks) == []
    assert [logged.levelname for logged in caplog.records if logged.name == reaction_failed.__name__] == ["WARNING"]


def _errors_logged(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


_INVALID_UPDATE_LINE = "reaction handler 'react_tool' for interaction r1 failed: invalid_update"


async def test_an_invalid_update_at_the_submit_check_is_logged_at_every_failure_without_the_typed_value(
    forms, hooks, caplog
):
    await forms.opened("r1")
    forms.program(_misfits)

    for _ in range(2):
        with pytest.raises(FormReactionHandlerError):
            await enforce_submitted_check("r1", AnswerFormat.FORM, _PAYLOAD, {"name": _TYPED})

    logged = _errors_logged(caplog)
    assert [record.getMessage() for record in logged] == [_INVALID_UPDATE_LINE] * 2
    assert [record.exc_info for record in logged] == [None, None]
    assert _TYPED not in caplog.text


@pytest.mark.parametrize("run", [_raises, _never_ends])
async def test_a_program_that_raises_or_times_out_at_the_submit_check_is_logged_once(
    forms, hooks, monkeypatch, caplog, run
):
    monkeypatch.setattr(forms.settings, "reaction_deadline_seconds", 0.05)
    await forms.opened("r1")
    forms.program(run)

    with pytest.raises(FormReactionHandlerError):
        await enforce_submitted_check("r1", AnswerFormat.FORM, _PAYLOAD, {"name": _TYPED})

    assert len(_errors_logged(caplog)) == 1


async def test_an_invalid_update_is_left_to_a_door_that_logs_it(forms, hooks, caplog):
    await forms.opened("r1")
    forms.program(_misfits)

    await _fails()

    assert _errors_logged(caplog) == []
