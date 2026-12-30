"""Builtin ``ask`` tool: a thin shim over the interactions helper. It must
forward every argument verbatim, return the helper's ``AskAnswer`` as JSON (an async park's
sentinel as is), and never swallow a timeout.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from fastmcp.tools import Tool
from tai42_contract.conversations import ReplyTo, ReplyToStatus
from tai42_contract.interactions import AnswerMismatchPolicy, AskAnswer, InteractionResponse, SuspendedInteraction
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.access_control.write_audience import AudienceOutsidePersonError, UnknownAudienceError
from tai42_skeleton.interactions import InteractionStore, InteractionTimeoutError
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.tools.builtin import interactions as builtin_interactions

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.client_ctx import client_ctx_recording
from ..._fakes.principal_rows import principal_rows
from ..._interactions_store import await_add_event, configure_interactions_store


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # the interactions surface is OFF with no Redis. These tests exercise the ON
    # feature, so configure its store — the fake connection still stands in; only the
    # presence gate reads this env var. The settings are cached, so clear the cache after
    # setting the env (an earlier test may have cached the unconfigured value) and again on
    # teardown so the configured value does not leak to a later test.
    configure_interactions_store(monkeypatch)
    interactions_settings.cache_clear()
    yield
    interactions_settings.cache_clear()


@contextmanager
def _restricted(own_id: str, owner: str | None = None) -> Iterator[None]:
    """Bind a RESTRICTED owned-key caller isolated to its OWN id ``own_id``. The owner
    claim (a DISTINCT ``owner-of-{own_id}`` by default) is what MARKS the caller
    restricted, but the isolation identity is its own id — each key is its own island —
    so the write clamp scopes writes to ``own_id``, never the owner."""
    owner_claim = owner if owner is not None else f"owner-of-{own_id}"
    with bound_caller_identity(own_id, owner=owner_claim):
        yield


class _RecordingHelper:
    def __init__(self, *, answer: object = None, raise_exc: Exception | None = None) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self._answer = answer
        self._raise = raise_exc

    async def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        if self._raise is not None:
            raise self._raise
        return self._answer


def _answered(answer: object) -> AskAnswer:
    """The helper's sync result for ``answer``, quoting nothing and carrying no params."""
    return AskAnswer(answer=answer, reply_to=None, params=None)


def _answered_json(answer: object) -> dict[str, object]:
    """The tool's result for :func:`_answered` ``answer``: the ``AskAnswer`` JSON."""
    return {"answer": answer, "reply_to": None, "params": None}


async def test_a_sync_ask_returns_the_answer_with_its_quote_and_params_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    quote = ReplyTo(message_id="M-1", status=ReplyToStatus.FOUND, text="the earlier message")
    helper = _RecordingHelper(answer=AskAnswer(answer={"a": 1}, reply_to=quote, params={"button_payload": "P1"}))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Which?", answer_format="free")

    assert result == {
        "answer": {"a": 1},
        "reply_to": {"message_id": "M-1", "status": "found", "text": "the earlier message"},
        "params": {"button_payload": "P1"},
    }


async def test_an_async_ask_returns_the_park_sentinel_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = SuspendedInteraction(interaction_id="i-1")
    monkeypatch.setattr(builtin_interactions, "_ask", _RecordingHelper(answer=sentinel))

    assert await builtin_interactions.ask("Ping?", mode="async") is sentinel


def test_the_ask_tool_declares_the_ask_answer_object_as_its_output_schema() -> None:
    schema = builtin_interactions._ANSWER_SCHEMA
    assert "x-fastmcp-wrap-result" not in schema
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"answer", "reply_to", "params"}
    assert set(schema["required"]) == {"answer", "reply_to", "params"}


async def test_ask_forwards_arguments_and_returns_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(answer=_answered("blue"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask(
        "Favourite colour?",
        answer_format="select",
        options=["red", "blue"],
        schema=None,
        group_id="g1",
        timeout=30.0,
        link=None,
    )

    assert result == _answered_json("blue")
    assert helper.calls == [
        (
            ("Favourite colour?",),
            {
                "answer_format": "select",
                "options": ["red", "blue"],
                "schema": None,
                "data": None,
                "pages": None,
                "reaction_tool": None,
                "reactions": None,
                "wording": None,
                "time_zone": None,
                "group_id": "g1",
                "timeout": 30.0,
                "link": None,
                "channel": None,
                "recipient": None,
                "on_mismatch": AnswerMismatchPolicy.RETRY,
                "audience": None,
                "media": None,
                "mode": "sync",
                "expiry_at": None,
                "to": "user",
                "payload": None,
                "on_expiry": "kill",
            },
        )
    ]


async def test_ask_defaults_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(answer=_answered("hi"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Anything?")

    assert result == _answered_json("hi")
    assert helper.calls == [
        (
            ("Anything?",),
            {
                "answer_format": "text",
                "options": None,
                "schema": None,
                "data": None,
                "pages": None,
                "reaction_tool": None,
                "reactions": None,
                "wording": None,
                "time_zone": None,
                "group_id": None,
                "timeout": None,
                "link": None,
                "channel": None,
                "recipient": None,
                "on_mismatch": AnswerMismatchPolicy.RETRY,
                "audience": None,
                "media": None,
                "mode": "sync",
                "expiry_at": None,
                "to": "user",
                "payload": None,
                "on_expiry": "kill",
            },
        )
    ]


async def test_ask_forwards_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Ping?", channel="telegram")

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["channel"] == "telegram"


async def test_ask_forwards_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Ping?", channel="telegram", recipient="@ops")

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["channel"] == "telegram"
    assert helper.calls[0][1]["recipient"] == "@ops"


async def test_ask_forwards_on_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    # The tool's ``on_mismatch`` string is coerced to the contract policy enum and
    # forwarded to the helper, so a tool author can set the bridge digression policy.
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Ping?", channel="telegram", on_mismatch="bridge")

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["on_mismatch"] is AnswerMismatchPolicy.BRIDGE


async def test_ask_forwards_wording_rejected_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    # The caller's refusal sentence rides the wording catalogue and is forwarded verbatim;
    # on_mismatch defaults to retry.
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    wording = {"answer": {"rejected": "Please answer yes or no ({reason})."}}
    result = await builtin_interactions.ask("Ping?", channel="telegram", wording=wording)

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["wording"] == wording
    assert helper.calls[0][1]["on_mismatch"] is AnswerMismatchPolicy.RETRY


def test_ask_tool_schema_advertises_the_wording_and_mismatch_fields() -> None:
    # The typed signature fastmcp derives advertises the fields to the LLM: a bounded
    # retry|bridge on_mismatch choice defaulting to retry, and an optional wording object.
    # Neither is required, so every existing ask keeps working unchanged.
    from fastmcp.utilities.types import get_cached_typeadapter

    schema = get_cached_typeadapter(builtin_interactions.ask).json_schema()
    props = schema["properties"]
    assert props["on_mismatch"]["enum"] == ["retry", "bridge"]
    assert props["on_mismatch"]["default"] == "retry"
    assert "wording" in props
    assert "on_mismatch" not in schema.get("required", [])
    assert "wording" not in schema.get("required", [])


async def test_ask_forwards_media(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    media = [{"kind": "image", "url": "https://cdn.example/p.png", "caption": "A product"}]
    result = await builtin_interactions.ask("Which?", media=media)

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["media"] == media


async def test_ask_forwards_mode_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    expiry = datetime.now(UTC) + timedelta(hours=1)
    await builtin_interactions.ask("Ping?", mode="async", expiry_at=expiry)

    assert helper.calls[0][1]["mode"] == "async"
    assert helper.calls[0][1]["expiry_at"] == expiry


async def test_ask_forwards_reaction_tool_and_reactions(monkeypatch: pytest.MonkeyPatch) -> None:
    # A reacting-form ask through the TOOL door forwards both reaction halves to the ask
    # seam verbatim, so a form sent via run_tool/agent/MCP can react.
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    reactions = {"field_changed": True, "submitted": True, "choices": ["city"]}
    result = await builtin_interactions.ask(
        "Pick?",
        answer_format="form",
        mode="async",
        reaction_tool="recalc",
        reactions=reactions,
    )

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["reaction_tool"] == "recalc"
    assert helper.calls[0][1]["reactions"] == reactions


async def test_ask_forwards_reaction_fields_as_none_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # A plain ask forwards both reaction halves as None, so a static form is unchanged.
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Anything?")

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["reaction_tool"] is None
    assert helper.calls[0][1]["reactions"] is None


async def test_ask_forwards_the_wording_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    # The caller's per-send wording catalogue crosses the TOOL door verbatim, so a form/select/
    # question sent via run_tool/agent/MCP can localize every platform-drawn text.
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    wording = {"form": {"open": "Rellenar", "cancel": "Cancelar", "back": "Atras", "title": "Formulario"}}
    result = await builtin_interactions.ask("Pick?", answer_format="form", wording=wording)

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["wording"] == wording


async def test_ask_forwards_the_wording_as_none_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # A plain ask forwards the wording catalogue as None, so the surfaces keep their defaults.
    helper = _RecordingHelper(answer=_answered("ok"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    result = await builtin_interactions.ask("Anything?")

    assert result == _answered_json("ok")
    assert helper.calls[0][1]["wording"] is None


async def test_ask_propagates_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _RecordingHelper(raise_exc=InteractionTimeoutError("no answer"))
    monkeypatch.setattr(builtin_interactions, "_ask", helper)

    with pytest.raises(InteractionTimeoutError, match="no answer"):
        await builtin_interactions.ask("Still there?")


# -- the one write clamp on the ask's door -----------------------------------
# Exercised end-to-end through the agent-facing builtin shim over the REAL helper
# (no monkeypatched helper), so the clamp is proven on the surface an agent uses.


@pytest.fixture
def principals(monkeypatch: pytest.MonkeyPatch) -> None:
    principal_rows(monkeypatch, {"alice": "human", "bob": "human", "robot": "service"})


async def _persisted_addressee(
    fake_redis, store: InteractionStore, *, audience: str | None
) -> tuple[str | None, str | None, str | None]:
    """Drive the blocking shim to completion with ``audience``: answer the question the moment
    it is persisted and return the stored request's ``(audience, audience_kind, key)``."""
    captured: dict[str, tuple[str | None, str | None, str | None]] = {}

    async def answer_when_asked() -> None:
        interaction_id, group_id = await await_add_event(fake_redis, store)
        state = await store.get_state(fake_redis, interaction_id)
        assert state is not None
        captured["addressee"] = (state.request.audience, state.request.audience_kind, state.request.key)
        await store.record_answer(
            fake_redis,
            InteractionResponse(
                interaction_id=interaction_id,
                answer="ok",
                answered_by="tester",
                answered_at=datetime.now(UTC),
            ),
            group_id,
            reply_ttl=60,
        )

    answerer = asyncio.create_task(answer_when_asked())
    result = await builtin_interactions.ask("proceed?", audience=audience, timeout=WAIT_TIMEOUT_S)
    await answerer
    assert result == _answered_json("ok")
    return captured["addressee"]


def _no_connection(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(helper_module, "client_ctx", client_ctx_recording(calls))
    return calls


@pytest.mark.usefixtures("principals")
async def test_a_member_s_ask_naming_another_person_is_refused_before_any_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _no_connection(monkeypatch)
    with (
        _restricted("k-bob", owner="bob"),
        pytest.raises(
            AudienceOutsidePersonError, match="a write may address only a principal of the writer's own person"
        ),
    ):
        await builtin_interactions.ask("proceed?", audience="alice")
    assert calls == []


@pytest.mark.usefixtures("principals")
async def test_an_ask_naming_no_principal_is_refused_before_any_state(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _no_connection(monkeypatch)
    with pytest.raises(UnknownAudienceError, match="audience ghost names no principal"):
        await builtin_interactions.ask("proceed?", audience="ghost")
    assert calls == []


@pytest.mark.usefixtures("principals")
@pytest.mark.parametrize(
    ("writer", "audience", "addressee"),
    [
        pytest.param(
            {"user_id": "k-bob", "owner": "bob"}, None, ("bob", "human", "k-bob"), id="member-key-unaddressed"
        ),
        pytest.param(
            {"user_id": "k-bob", "owner": "bob"}, "bob", ("bob", "human", "k-bob"), id="member-key-own-principal"
        ),
        pytest.param({"user_id": "bob"}, None, ("bob", "human", None), id="member-account-unaddressed"),
        pytest.param(
            {"user_id": "root", "is_admin": True}, "robot", ("robot", "service", None), id="administrator-service"
        ),
        pytest.param(
            {"user_id": "k-root", "owner": "root", "is_admin": True},
            "robot",
            ("robot", "service", "k-root"),
            id="administrator-key-service",
        ),
        pytest.param({"user_id": "root", "is_admin": True}, None, (None, None, None), id="administrator-unaddressed"),
    ],
)
async def test_the_ask_s_record_carries_the_addressee_its_kind_and_the_raising_key(
    monkeypatch, fake_redis, fake_client_ctx, writer: dict, audience: str | None, addressee: tuple
) -> None:
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    store = InteractionStore(helper_module.interactions_settings().key_prefix)
    with bound_caller_identity(**writer):
        assert await _persisted_addressee(fake_redis, store, audience=audience) == addressee


# -- the parked-entry tools answer compact entries ---------------------------


_ENTRY_KEYS = {"id": "c1", "status": "asking", "to": "caller", "question": "proceed?", "answer_format": "confirm"}


class _ParkedInteractions:
    """An interactions facet double whose run has one caller ask parked."""

    def _entry(self):
        from tai42_contract.interactions import ParkedEntry

        return ParkedEntry.model_validate(_ENTRY_KEYS)

    def _asks_outcome(self, **kwargs):
        from tai42_contract.interactions import SuspendedInteraction, VisitOutcome

        sentinel = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])
        return VisitOutcome(kind="asks", asks=[self._entry()], suspended=sentinel, **kwargs)

    async def list_parked(self):
        return [self._entry()]

    async def resume_parked(self, interaction_id, payload=None):
        return self._asks_outcome(action="resumed")

    async def cancel_parked(self, ids):
        return self._asks_outcome(action="started", cancelled=list(ids))


@pytest.fixture
def parked_facet(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from tai42_contract.app import tai42_app

    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(interactions=_ParkedInteractions()))


async def test_list_parked_answers_each_entry_without_its_unset_fields(parked_facet: None) -> None:
    # An entry's unset optional fields are absent from the tool's answer, never null keys.
    assert await builtin_interactions.list_parked() == [_ENTRY_KEYS]


def test_list_parked_says_which_fields_an_entry_of_each_status_has() -> None:
    description = " ".join((Tool.from_function(builtin_interactions.list_parked).description or "").split())

    assert (
        "Each entry has its ``id`` and ``status``; an ``asking`` one also has its addressing (``to``, ``asked_by``), "
        "``question`` and answer-format fields, a ``finished`` one its ``result``, a ``failed`` one its ``error``; "
        "a ``running`` one may have its ``id`` and ``status`` alone."
    ) in description


async def test_resume_parked_answers_its_new_asks_without_their_unset_fields(parked_facet: None) -> None:
    answer = await builtin_interactions.resume_parked("c1", "yes")

    assert answer["asks"] == [_ENTRY_KEYS]


async def test_cancel_parked_answers_its_remaining_asks_without_their_unset_fields(parked_facet: None) -> None:
    answer = await builtin_interactions.cancel_parked(["c0"])

    assert answer["cancelled"] == ["c0"]
    assert answer["asks"] == [_ENTRY_KEYS]
