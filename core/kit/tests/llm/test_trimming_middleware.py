"""TrimmingMiddleware.before_model: id backfill, the newest-human invariant
(unservable-overflow raise + partial-trim warning), and the no-change
short-circuit. Plus the _build_middleware unsupported-method guard.
"""

import base64
import logging
from typing import Any

import pytest
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime
from pydantic import ValidationError

from tai42_kit.llm.middleware import context_overflow as co
from tai42_kit.llm.middleware import trimming as tr
from tai42_kit.llm.middleware.trimming import TrimmingBudgetTooSmallError, TrimmingMiddleware
from tai42_kit.llm.settings import ContextOverflowEffective, TrimmingMiddlewareSettings

# before_model ignores the runtime (noqa ARG002); a default-constructed Runtime
# satisfies the parameter type without needing a live graph execution context.
_RUNTIME: Runtime[None] = Runtime()


def _trimming(system_prompt: SystemMessage | None = None, **settings: Any) -> TrimmingMiddleware:
    return TrimmingMiddleware(system_prompt=system_prompt, settings=TrimmingMiddlewareSettings(**settings))


def test_before_model_backfills_missing_ids_and_partial_trims():
    mw = _trimming(max_tokens=40)
    msgs: list[AnyMessage] = [
        HumanMessage("a " * 40, id=None),
        AIMessage("b " * 40, id=None),
        HumanMessage("c " * 5, id=None),
    ]
    # None of these have ids yet.
    assert all(m.id is None for m in msgs)
    update = mw.before_model({"messages": msgs}, _RUNTIME)
    # Every message got an id assigned in place.
    assert all(m.id is not None for m in msgs)
    # A trim happened -> a full-clear directive plus the trimmed tail.
    assert update is not None
    assert isinstance(update["messages"][0], RemoveMessage)
    assert update["messages"][0].id == REMOVE_ALL_MESSAGES
    # The newest human message survives the trim.
    assert msgs[-1].id in {m.id for m in update["messages"][1:]}


def test_before_model_no_change_returns_none():
    mw = _trimming(max_tokens=100_000)
    msgs: list[AnyMessage] = [HumanMessage("hi", id="1")]
    # History already fits -> trimming is a no-op, signalled by None.
    assert mw.before_model({"messages": msgs}, _RUNTIME) is None


def test_under_budget_input_is_untouched_without_warning(caplog):
    mw = _trimming(max_tokens=100_000)
    msgs: list[AnyMessage] = [
        SystemMessage("you are a helper", id="s"),
        HumanMessage("hi", id="1"),
    ]
    with caplog.at_level(logging.WARNING, logger="tai42_kit.llm.middleware.trimming"):
        assert mw.before_model({"messages": msgs}, _RUNTIME) is None
    assert caplog.records == []


def test_partial_trim_keeps_newest_human_and_warns(caplog):
    mw = _trimming(max_tokens=30)
    msgs: list[AnyMessage] = [
        HumanMessage("a " * 40, id="1"),
        AIMessage("b " * 40, id="2"),
        HumanMessage("c " * 5, id="3"),
    ]
    with caplog.at_level(logging.WARNING, logger="tai42_kit.llm.middleware.trimming"):
        update = mw.before_model({"messages": msgs}, _RUNTIME)
    assert update is not None
    kept_ids = {m.id for m in update["messages"][1:]}
    # Newest human kept, older turns dropped.
    assert "3" in kept_ids
    assert "1" not in kept_ids
    assert "2" not in kept_ids
    # The partial trim is announced, naming the count and the budget.
    assert len(caplog.records) == 1
    warning = caplog.records[0].getMessage()
    assert "1 of 3 message" in warning
    assert "30-token budget" in warning
    assert "(TRIMMING_MIDDLEWARE_MAX_TOKENS, or the model call's own)" in warning


def test_overflow_dropping_newest_human_raises_named_error():
    mw = _trimming(max_tokens=10)
    human_text = "UNIQUEHUMANTOKEN " * 20
    msgs: list[AnyMessage] = [
        SystemMessage("s " * 50, id="s"),
        HumanMessage(human_text, id="h"),
    ]
    with pytest.raises(TrimmingBudgetTooSmallError) as excinfo:
        mw.before_model({"messages": msgs}, _RUNTIME)
    message = str(excinfo.value)
    # Budget + env key present for an operator; the message text never leaks.
    assert "10" in message
    assert "(TRIMMING_MIDDLEWARE_MAX_TOKENS, or the model call's own)" in message
    assert "UNIQUEHUMANTOKEN" not in message


def test_system_prompt_tokens_count_against_the_budget():
    # The per-run system prompt lives outside graph state, yet it is part of every
    # outgoing request: with include_system=True its tokens count against
    # max_tokens, so a history that alone fits the budget is trimmed down to
    # budget-minus-prompt.
    from langchain_core.messages.utils import count_tokens_approximately

    msgs: list[AnyMessage] = [
        HumanMessage("a " * 40, id="1"),
        AIMessage("b " * 40, id="2"),
        HumanMessage("c", id="3"),
    ]
    budget = count_tokens_approximately(msgs)
    system_prompt = SystemMessage("s " * 20)

    # The same budget without a system prompt keeps the whole history.
    assert _trimming(max_tokens=budget).before_model({"messages": msgs}, _RUNTIME) is None

    mw = _trimming(system_prompt=system_prompt, max_tokens=budget)
    update = mw.before_model({"messages": msgs}, _RUNTIME)
    assert update is not None
    kept = update["messages"][1:]
    # Older turns were dropped, the newest human survives, and the trimmed
    # history plus the system prompt now fits the configured budget.
    kept_ids = {m.id for m in kept}
    assert "3" in kept_ids
    assert len(kept) < len(msgs)
    assert count_tokens_approximately([system_prompt, *kept]) <= budget


def test_include_system_false_leaves_the_budget_to_history_alone():
    # include_system=False scopes max_tokens to the history only: the per-run
    # system prompt is not counted, so a history that fits stays untouched.
    from langchain_core.messages.utils import count_tokens_approximately

    msgs: list[AnyMessage] = [
        HumanMessage("a " * 40, id="1"),
        AIMessage("b " * 40, id="2"),
        HumanMessage("c", id="3"),
    ]
    budget = count_tokens_approximately(msgs)
    mw = _trimming(system_prompt=SystemMessage("s " * 20), max_tokens=budget, include_system=False)
    assert mw.before_model({"messages": msgs}, _RUNTIME) is None


def test_overflow_with_system_prompt_names_it_in_the_error():
    # A budget too small for the system prompt plus the newest human message is
    # an unservable overflow; the error carries the measured totals and the env
    # key, never the message text.
    from langchain_core.messages.utils import count_tokens_approximately

    system_prompt = SystemMessage("s " * 50)
    human = HumanMessage("UNIQUEHUMANTOKEN " * 20, id="h")
    mw = _trimming(system_prompt=system_prompt, max_tokens=10)
    with pytest.raises(TrimmingBudgetTooSmallError) as excinfo:
        mw.before_model({"messages": [human]}, _RUNTIME)
    message = str(excinfo.value)
    required = count_tokens_approximately([system_prompt, human])
    assert f"{required} tokens needed" in message
    assert "(TRIMMING_MIDDLEWARE_MAX_TOKENS, or the model call's own)" in message
    assert "UNIQUEHUMANTOKEN" not in message


def test_full_wipe_with_human_present_raises(monkeypatch):
    # The wipe-everything case is subsumed by the invariant raise: an empty
    # output while a human message was present is an unservable overflow.
    mw = _trimming(max_tokens=10)
    monkeypatch.setattr(tr, "trim_messages", lambda messages, **kw: [])
    msgs: list[AnyMessage] = [HumanMessage("x", id="1")]
    with pytest.raises(TrimmingBudgetTooSmallError):
        mw.before_model({"messages": msgs}, _RUNTIME)


def test_history_without_human_message_does_not_raise(caplog):
    # System-only / ai-only histories have no newest human to protect; the
    # invariant must not fire spuriously.
    mw = _trimming(max_tokens=100_000)
    system_only: list[AnyMessage] = [SystemMessage("you are a helper", id="s")]
    ai_only: list[AnyMessage] = [AIMessage("prior answer", id="a")]
    with caplog.at_level(logging.WARNING, logger="tai42_kit.llm.middleware.trimming"):
        assert mw.before_model({"messages": system_only}, _RUNTIME) is None
        assert mw.before_model({"messages": ai_only}, _RUNTIME) is None
    assert caplog.records == []


async def test_abefore_model_reuses_sync_path():
    mw = _trimming(max_tokens=100_000)
    msgs: list[AnyMessage] = [HumanMessage("hi", id="1")]
    assert await mw.abefore_model({"messages": msgs}) is None


async def test_build_middleware_rejects_unknown_method():
    with pytest.raises(ValueError, match="Unsupported context-overflow method"):
        await co._build_middleware("bogus", ContextOverflowEffective.installation())


def test_the_first_strategy_counts_the_system_prompt_and_trims():
    msgs: list[AnyMessage] = [HumanMessage("a", id="1"), AIMessage("b " * 40, id="2"), HumanMessage("c", id="3")]
    budget = tr.count_tokens_approximately(msgs)

    assert _trimming(strategy="first", max_tokens=budget).before_model({"messages": msgs}, _RUNTIME) is None
    prompted = _trimming(system_prompt=SystemMessage("s"), strategy="first", max_tokens=budget)
    update = prompted.before_model({"messages": msgs}, _RUNTIME)

    assert update is not None
    assert [m.id for m in update["messages"][1:]] == ["1", "3"]


def _tool_turn(name: str, result: str) -> list[AnyMessage]:
    call = {"name": "look", "args": {}, "id": name}
    return [AIMessage("", id=f"{name}-call", tool_calls=[call]), ToolMessage(result, id=name, tool_call_id=name)]


def _kept_by_first(messages: list[AnyMessage], budget: int, **options: Any) -> list[str | None]:
    middleware = _trimming(strategy="first", max_tokens=budget, **options)
    update = middleware.before_model({"messages": messages}, _RUNTIME)
    return [m.id for m in (messages if update is None else update["messages"][1:])]


def test_the_first_strategy_keeps_the_current_turn_whole_and_the_earliest_messages_beside_it():
    turn: list[AnyMessage] = [HumanMessage("now", id="now"), *_tool_turn("found", "r " * 20)]
    msgs: list[AnyMessage] = [HumanMessage("a", id="1"), AIMessage("b", id="2"), HumanMessage("c " * 40, id="3"), *turn]
    kept_turn = [m.id for m in turn]
    turn_tokens = tr.count_tokens_approximately(turn)
    whole = tr.count_tokens_approximately(msgs)

    assert _kept_by_first(msgs, whole) == [m.id for m in msgs]
    assert _kept_by_first(msgs, whole - 1) == ["1", "2", *kept_turn]
    assert _kept_by_first(msgs, turn_tokens) == kept_turn
    assert _kept_by_first(msgs, whole - 1, end_on="human") == ["1", "2", *kept_turn]


def test_the_first_strategy_keeps_no_earlier_tool_call_without_its_result():
    turn: list[AnyMessage] = [HumanMessage("now", id="now")]
    msgs: list[AnyMessage] = [HumanMessage("a", id="1"), *_tool_turn("old", "r " * 40), *turn]

    assert _kept_by_first(msgs, tr.count_tokens_approximately(msgs) - 1) == ["1", "now"]


@pytest.mark.parametrize("end", ["the person's message", "a tool's result"])
def test_the_first_strategy_cuts_the_last_message_of_a_turn_over_the_budget_where_it_may(end: str):
    long = "\n".join(["word"] * 200)
    turn: list[AnyMessage] = [HumanMessage(long, id="now")]
    if end == "a tool's result":
        turn = [HumanMessage("now", id="now"), *_tool_turn("found", long)]
    middleware = _trimming(strategy="first", max_tokens=100, allow_partial=True)

    update = middleware.before_model({"messages": [HumanMessage("a", id="1"), *turn]}, _RUNTIME)

    assert update is not None
    kept = update["messages"][1:]
    assert [m.id for m in kept] == [m.id for m in turn]
    assert 0 < len(kept[-1].content) < len(long)
    assert tr.count_tokens_approximately(kept) <= 100


def test_the_first_strategy_raises_where_a_cut_would_lose_a_message_of_the_turn():
    long = "\n".join(["word"] * 200)
    turn: list[AnyMessage] = [HumanMessage("now", id="now"), *_tool_turn("one", long), *_tool_turn("two", "r")]
    middleware = _trimming(strategy="first", max_tokens=100, allow_partial=True)

    with pytest.raises(TrimmingBudgetTooSmallError, match="and the messages after it"):
        middleware.before_model({"messages": turn}, _RUNTIME)


@pytest.mark.parametrize("strategy", ["first", "last"])
def test_a_turn_over_the_budget_raises_with_the_tokens_the_whole_turn_needs(strategy: str):
    turn: list[AnyMessage] = [HumanMessage("now", id="now"), *_tool_turn("found", "r " * 40)]
    needed = tr.count_tokens_approximately(turn)
    middleware = _trimming(strategy=strategy, max_tokens=needed - 1)

    with pytest.raises(
        TrimmingBudgetTooSmallError,
        match=rf"cannot fit the newest human message and the messages after it \({needed} tokens needed\)",
    ):
        middleware.before_model({"messages": [HumanMessage("a", id="1"), *turn]}, _RUNTIME)


_LONG_LINE = "w" * 900
_IMAGE = {"type": "image", "url": "https://example.com/a.png"}


@pytest.mark.parametrize(
    ("strategy", "content"),
    [
        ("first", f"\n{_LONG_LINE}"),
        ("last", f"{_LONG_LINE}\n"),
        ("first", [{"type": "text", "text": " "}, {"type": "text", "text": _LONG_LINE}]),
        ("last", [{"type": "text", "text": _LONG_LINE}, {"type": "text", "text": ""}]),
        ("first", [_IMAGE, {"type": "text", "text": _LONG_LINE}]),
        ("last", [{"type": "text", "text": _LONG_LINE}, _IMAGE]),
    ],
    ids=["blank first line", "blank last line", "blank first block", "empty last block", "image first", "image last"],
)
def test_a_cut_that_would_leave_none_of_the_persons_text_raises(strategy: str, content: Any):
    middleware = _trimming(strategy=strategy, max_tokens=150, allow_partial=True)

    with pytest.raises(TrimmingBudgetTooSmallError, match="the newest human message"):
        middleware.before_model({"messages": [HumanMessage(content, id="now")]}, _RUNTIME)


def test_a_cut_that_would_leave_none_of_a_tool_results_text_raises():
    turn: list[AnyMessage] = [HumanMessage("now", id="now"), *_tool_turn("found", f"\n{_LONG_LINE}")]
    middleware = _trimming(strategy="first", max_tokens=150, allow_partial=True)

    with pytest.raises(TrimmingBudgetTooSmallError, match="and the messages after it"):
        middleware.before_model({"messages": turn}, _RUNTIME)


@pytest.mark.parametrize(
    ("strategy", "earlier", "options", "kept"),
    [
        ("first", [HumanMessage("a", id="1"), AIMessage(f"\n{_LONG_LINE}", id="2")], {}, ["1", "now"]),
        ("last", [HumanMessage(f"{_LONG_LINE}\n", id="1"), AIMessage("b", id="2")], {}, ["2", "now"]),
        ("last", [HumanMessage(f"{_LONG_LINE}\n", id="1"), AIMessage("b", id="2")], {"start_on": "human"}, ["now"]),
    ],
    ids=["the first strategy", "the last strategy", "a start constraint"],
)
def test_an_earlier_message_a_cut_would_empty_is_dropped(
    strategy: str, earlier: list[AnyMessage], options: dict[str, Any], kept: list[str]
):
    middleware = _trimming(strategy=strategy, max_tokens=100, allow_partial=True, **options)

    update = middleware.before_model({"messages": [*earlier, HumanMessage("c", id="now")]}, _RUNTIME)

    assert update is not None
    assert [m.id for m in update["messages"][1:]] == kept


def test_the_last_strategy_cuts_the_persons_message_where_it_may():
    long = "\n".join(["word"] * 200)
    middleware = _trimming(strategy="last", max_tokens=100, allow_partial=True)

    update = middleware.before_model({"messages": [HumanMessage(long, id="now")]}, _RUNTIME)

    assert update is not None
    [kept] = update["messages"][1:]
    assert kept.text.strip()
    assert long.endswith(kept.text)


@pytest.mark.parametrize("dropped", [1, 2, 3, 4])
def test_the_last_strategy_keeps_no_tool_result_without_its_call(dropped: int):
    calls = [{"name": "look", "args": {}, "id": name} for name in ("r1", "r2")]
    msgs: list[AnyMessage] = [
        HumanMessage("a", id="1"),
        AIMessage("", id="calls", tool_calls=calls),
        ToolMessage("r", id="r1", tool_call_id="r1"),
        ToolMessage("r", id="r2", tool_call_id="r2"),
        AIMessage("b", id="2"),
        HumanMessage("c", id="now"),
    ]
    middleware = _trimming(max_tokens=tr.count_tokens_approximately(msgs[dropped:]))

    update = middleware.before_model({"messages": msgs}, _RUNTIME)

    assert update is not None
    whole = ["calls", "r1", "r2"] if dropped == 1 else []
    assert [m.id for m in update["messages"][1:]] == [*whole, "2", "now"]


def test_the_default_token_budget_is_10000():
    assert TrimmingMiddlewareSettings().max_tokens == 10_000


def test_a_start_constraint_with_the_first_strategy_is_refused():
    with pytest.raises(ValidationError, match="TRIMMING_MIDDLEWARE_START_ON needs TRIMMING_MIDDLEWARE_STRATEGY=last"):
        TrimmingMiddlewareSettings(strategy="first", start_on="human")


_PDF = base64.b64encode(b"%PDF-1.7" + b"0" * 30_000).decode()


@pytest.mark.parametrize(
    "file",
    [
        {"type": "file", "base64": _PDF, "mime_type": "application/pdf"},
        {"type": "file", "file": {"file_data": f"data:application/pdf;base64,{_PDF}", "filename": "a.pdf"}},
    ],
    ids=["library", "chat-completions"],
)
def test_a_file_counts_at_a_fixed_cost_and_not_by_its_encoded_text(file: dict[str, Any]):
    said: list[AnyMessage] = [HumanMessage("hello", id="1"), AIMessage("hi", id="2")]
    asked = HumanMessage([{"type": "text", "text": "Sum up."}, file], id="now")

    assert _trimming().before_model({"messages": [*said, asked]}, _RUNTIME) is None


@pytest.mark.parametrize("strategy", ["first", "last"])
@pytest.mark.parametrize("over_budget", [False, True])
def test_an_end_constraint_never_cuts_the_current_turns_own_tool_results(strategy: str, over_budget: bool):
    turn: list[AnyMessage] = [HumanMessage("now", id="now"), *_tool_turn("found", "r " * 20)]
    msgs: list[AnyMessage] = [HumanMessage("a " * 40, id="1"), AIMessage("b", id="2"), *turn]
    budget = tr.count_tokens_approximately(turn if over_budget else msgs)
    middleware = _trimming(strategy=strategy, max_tokens=budget, end_on="human")

    update = middleware.before_model({"messages": msgs}, _RUNTIME)

    if not over_budget:
        assert update is None
        return
    assert update is not None
    assert update["messages"][1:] == turn


def test_an_end_constraint_ends_a_history_whose_turn_has_no_tool_result():
    msgs: list[AnyMessage] = [HumanMessage("a", id="1"), AIMessage("b", id="2")]

    update = _trimming(end_on="human").before_model({"messages": msgs}, _RUNTIME)

    assert update is not None
    assert [m.id for m in update["messages"][1:]] == ["1"]
