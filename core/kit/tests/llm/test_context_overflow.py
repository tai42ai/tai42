import asyncio
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langchain.agents.middleware import (
    ContextEditingMiddleware,
    SummarizationMiddleware,
)
from langchain.agents.middleware.context_editing import ClearToolUsesEdit
from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.runtime import Runtime
from pydantic import Field
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.llm.middleware.context_overflow import (
    HistorySummarizationMiddleware,
    areduce_context,
    context_overflow_middlewares,
)
from tai42_kit.llm.middleware.trimming import TrimmingMiddleware
from tai42_kit.llm.settings import (
    ContextEditingSettings,
    ContextOverflowEffective,
    ContextOverflowSettings,
    SummarizationMiddlewareSettings,
    TrimmingMiddlewareSettings,
)
from tai42_kit.settings import reset_all_settings


@contextmanager
def _bound_manager():
    """Bind an app whose resource manager renders the summary prompt."""
    fake = StoredTemplates()
    app = SimpleNamespace(storage=SimpleNamespace(resource_manager=fake))
    with tai42_app.bound(app):
        yield fake


def _summary_model(text: str = "SUMMARY") -> FakeListChatModel:
    """A chat model that answers every call with a fixed summary."""
    return FakeListChatModel(responses=[text])


def _tool_heavy_history() -> list:
    return [
        HumanMessage("hi", id="1"),
        AIMessage("", id="2", tool_calls=[{"id": "t1", "name": "foo", "args": {}}]),
        ToolMessage("X" * 400, id="3", tool_call_id="t1"),
        AIMessage("", id="4", tool_calls=[{"id": "t2", "name": "foo", "args": {}}]),
        ToolMessage("Y" * 400, id="5", tool_call_id="t2"),
        HumanMessage("thanks", id="6"),
    ]


def _settings(methods, *, trigger=100, keep=1, budget=4000, prompt=None, clear_at=50) -> ContextOverflowEffective:
    """The strategies ``methods``, at these bounds."""
    return ContextOverflowEffective(
        context_overflow=ContextOverflowSettings(methods=methods),
        trimming=TrimmingMiddlewareSettings(),
        summarization=SummarizationMiddlewareSettings(
            trigger_tokens=trigger, keep_messages=keep, trim_tokens_to_summarize=budget, summary_prompt=prompt
        ),
        context_editing=ContextEditingSettings(trigger_tokens=clear_at, keep_tool_results=1),
    )


class TestMiddlewareFactory:
    async def test_trimming_is_built_with_its_settings(self):
        settings = replace(_settings(["trimming"]), trimming=TrimmingMiddlewareSettings(max_tokens=77))
        [trimming] = await context_overflow_middlewares(_summary_model(), settings=settings)
        assert isinstance(trimming, TrimmingMiddleware)
        assert trimming.trim_kwargs["max_tokens"] == 77

    async def test_composed_methods_ordered_editing_before_summarization(self):
        # Input order is reversed; factory must reorder to canonical order.
        settings = _settings(["summarization", "context_editing"])
        mws = await context_overflow_middlewares(_summary_model(), settings=settings)
        assert [type(m).__name__ for m in mws] == [
            "ContextEditingMiddleware",
            "HistorySummarizationMiddleware",
        ]

    async def test_the_clearing_values_reach_the_clearing_and_the_summarization(self):
        clearing = ContextEditingSettings(
            trigger_tokens=7, keep_tool_results=2, clear_at_least=5, clear_tool_inputs=True, exclude_tools=["kept"]
        )
        settings = replace(_settings(["context_editing", "summarization"]), context_editing=clearing)
        [editing, summarizing] = await context_overflow_middlewares(_summary_model(), settings=settings)
        expected = ClearToolUsesEdit(
            trigger=7, keep=2, clear_at_least=5, clear_tool_inputs=True, exclude_tools=("kept",)
        )
        assert isinstance(editing, ContextEditingMiddleware)
        assert isinstance(summarizing, HistorySummarizationMiddleware)
        assert list(editing.edits) == [expected]
        assert summarizing._clearing == (expected,)

    async def test_summary_prompt_falls_back_to_default_when_unset(self):
        mws = await context_overflow_middlewares(_summary_model(), settings=_settings(["summarization"]))
        assert isinstance(mws[0], SummarizationMiddleware)
        assert mws[0].summary_prompt == DEFAULT_SUMMARY_PROMPT

    async def test_summary_prompt_inline_content_renders(self):
        settings = _settings(["summarization"], prompt=TemplatedText(content="CUSTOM PROMPT"))
        with _bound_manager():
            mws = await context_overflow_middlewares(_summary_model(), settings=settings)
        assert isinstance(mws[0], SummarizationMiddleware)
        assert mws[0].summary_prompt == "CUSTOM PROMPT\n\n{messages}"

    async def test_summary_prompt_resolves_a_stored_id(self):
        settings = _settings(["summarization"], prompt=TemplatedText(id="sum"))
        with _bound_manager() as manager:
            manager.templates["sum"] = "STORED PROMPT"
            mws = await context_overflow_middlewares(_summary_model(), settings=settings)
        assert isinstance(mws[0], SummarizationMiddleware)
        assert mws[0].summary_prompt == "STORED PROMPT\n\n{messages}"

    async def test_summary_prompt_missing_id_raises(self):
        settings = _settings(["summarization"], prompt=TemplatedText(id="absent"))
        with _bound_manager(), pytest.raises(TemplateNotFoundError, match="'absent'"):
            await context_overflow_middlewares(_summary_model(), settings=settings)


class TestAreduceContext:
    def test_no_change_returns_none(self):
        # Trigger far above this tiny history -> nothing to do.
        mw = ContextEditingMiddleware(edits=[ClearToolUsesEdit(trigger=1_000_000)])
        msgs = _tool_heavy_history()
        result = asyncio.run(areduce_context(msgs, _summary_model(), middlewares=[mw]))
        assert result is None

    def test_context_editing_clears_oldest_tool_output(self):
        mw = ContextEditingMiddleware(edits=[ClearToolUsesEdit(trigger=20, keep=1)])
        msgs = _tool_heavy_history()
        result = asyncio.run(areduce_context(msgs, _summary_model(), middlewares=[mw]))
        assert result is not None
        by_id = {m.id: m for m in result}
        assert by_id["3"].content == "[cleared]"  # oldest tool result cleared
        assert by_id["5"].content == "Y" * 400  # most recent tool result kept

    async def test_with_no_middlewares_given_it_reduces_as_the_installation_says(self, monkeypatch):
        monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["context_editing"]')
        monkeypatch.setenv("CONTEXT_EDITING_TRIGGER_TOKENS", "20")
        monkeypatch.setenv("CONTEXT_EDITING_KEEP_TOOL_RESULTS", "1")
        reset_all_settings()
        try:
            result = await areduce_context(_tool_heavy_history(), _summary_model())
        finally:
            monkeypatch.undo()
            reset_all_settings()
        assert result is not None
        assert [m.content for m in result if isinstance(m, ToolMessage)] == ["[cleared]", "Y" * 400]

    def test_trimming_drops_old_messages(self):
        mw = TrimmingMiddleware(settings=TrimmingMiddlewareSettings(max_tokens=80))
        msgs = [
            HumanMessage("aaaa " * 20, id=str(i)) if i % 2 == 0 else AIMessage("bbbb " * 20, id=str(i))
            for i in range(8)
        ]
        result = asyncio.run(areduce_context(msgs, _summary_model(), middlewares=[mw]))
        assert result is not None
        assert len(result) < len(msgs)
        # The invariant holds through areduce_context too: the newest human survives.
        assert "6" in {m.id for m in result}

    def test_summarization_replaces_history_with_summary(self):
        mw = SummarizationMiddleware(
            model=_summary_model("CONDENSED"),
            trigger=("tokens", 10),
            keep=("messages", 2),
        )
        msgs = [
            HumanMessage("hello " * 10, id=str(i)) if i % 2 == 0 else AIMessage("world " * 10, id=str(i))
            for i in range(8)
        ]
        result = asyncio.run(areduce_context(msgs, _summary_model(), middlewares=[mw]))
        assert result is not None
        assert "CONDENSED" in result[0].content
        # recent messages preserved verbatim after the summary
        assert result[-1].id == "7"

    def test_composed_editing_then_summarization(self):
        editing = ContextEditingMiddleware(edits=[ClearToolUsesEdit(trigger=20, keep=1)])
        summarizing = SummarizationMiddleware(
            model=_summary_model("CONDENSED"),
            trigger=("tokens", 10),
            keep=("messages", 2),
        )
        result = asyncio.run(
            areduce_context(_tool_heavy_history(), _summary_model(), middlewares=[editing, summarizing])
        )
        assert result is not None
        assert "CONDENSED" in result[0].content


def _history_with_a_large_file() -> list:
    """A short history whose first tool result is a file of 40,000 encoded characters."""
    file = {"type": "file", "base64": "A" * 40_000, "mime_type": "application/pdf"}
    return [
        HumanMessage("read it", id="1"),
        AIMessage("", id="2", tool_calls=[{"id": "t1", "name": "foo", "args": {}}]),
        ToolMessage([file], id="3", tool_call_id="t1"),
        AIMessage("", id="4", tool_calls=[{"id": "t2", "name": "foo", "args": {}}]),
        ToolMessage("ok", id="5", tool_call_id="t2"),
        HumanMessage("thanks", id="6"),
    ]


class _RecordingSummaryModel(FakeListChatModel):
    """A chat model that writes a fixed summary and keeps each prompt it was sent."""

    responses: list[str] = Field(default_factory=lambda: ["SUMMARY"])
    prompts: list[str] = Field(default_factory=list)

    def _call(self, messages, *arguments, **options):
        self.prompts.append(messages[0].text)
        return super()._call(messages, *arguments, **options)


async def _reduced(messages, model, settings):
    with _bound_manager():
        middlewares = await context_overflow_middlewares(model, settings=settings)
        return await areduce_context(messages, model, middlewares=middlewares)


class TestSummary:
    async def test_the_given_model_writes_the_summary(self):
        model = _RecordingSummaryModel()
        settings = _settings(["summarization"])
        reduced = await _reduced([HumanMessage("a" * 800, id="1"), HumanMessage("now", id="2")], model, settings)
        assert reduced is not None
        assert "SUMMARY" in reduced[0].text
        assert len(model.prompts) == 1

    async def test_a_summary_model_given_writes_the_summary_in_place_of_the_chats(self):
        chat, summary = _RecordingSummaryModel(), _RecordingSummaryModel(responses=["BY THE OTHER"])
        middlewares = await context_overflow_middlewares(
            chat, settings=_settings(["summarization"]), summary_model=summary
        )
        history = [HumanMessage("a" * 800, id="1"), HumanMessage("now", id="2")]
        reduced = await areduce_context(history, chat, middlewares=middlewares)
        assert reduced is not None
        assert "BY THE OTHER" in reduced[0].text
        assert (len(chat.prompts), len(summary.prompts)) == (0, 1)

    async def test_a_raw_graphs_summary_is_written_by_the_summary_model_it_gives(self, monkeypatch):
        monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["summarization"]')
        monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_TRIGGER_TOKENS", "100")
        monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES", "1")
        reset_all_settings()
        chat, summary = _RecordingSummaryModel(), _RecordingSummaryModel()
        history = [HumanMessage("a" * 800, id="1"), HumanMessage("now", id="2")]
        try:
            await areduce_context(history, chat, summary_model=summary)
            asked = (len(chat.prompts), len(summary.prompts))
            await areduce_context(history, chat)
        finally:
            monkeypatch.undo()
            reset_all_settings()
        assert asked == (0, 1)
        assert (len(chat.prompts), len(summary.prompts)) == (1, 1)

    @pytest.mark.parametrize(
        ("prompt", "opening"),
        [
            ('Sum it up as {"short": true}.', 'Sum it up as {"short": true}.\n\n<message'),
            ("Of {messages} write {one} line.", "Of <message"),
        ],
        ids=["no mark", "a mark"],
    )
    async def test_a_prompt_in_plain_words_is_sent_with_the_conversation(self, prompt, opening):
        model = _RecordingSummaryModel()
        settings = _settings(["summarization"], prompt=TemplatedText(content=prompt))
        await _reduced([HumanMessage("the question " * 60, id="1"), HumanMessage("now", id="2")], model, settings)
        [sent] = model.prompts
        assert sent.startswith(opening)
        assert "the question" in sent
        assert sent.endswith("write {one} line.") == ("{one}" in prompt)

    @pytest.mark.parametrize("large", ["result", "arguments"])
    async def test_a_message_over_the_budget_is_cut_and_the_rest_of_the_history_is_summarized(self, large):
        result, arguments = ("X" * 40_000, {}) if large == "result" else ("ok", {"text": "X" * 40_000})
        history = [
            HumanMessage("an older line", id="1"),
            AIMessage("an older answer", id="2"),
            HumanMessage("the question", id="3"),
            AIMessage("", id="4", tool_calls=[{"id": "t1", "name": "foo", "args": arguments}]),
            ToolMessage(result, id="5", tool_call_id="t1"),
            AIMessage("a later answer", id="6"),
            HumanMessage("now", id="7"),
        ]
        model = _RecordingSummaryModel()
        settings = _settings(["summarization"], budget=1000)
        await _reduced(history, model, settings)
        [sent] = model.prompts
        for line in ("an older line", "an older answer", "the question", "XXXX", "a later answer"):
            assert line in sent
        assert sent.count("X") < 4000

    async def test_the_question_is_summarized_with_the_last_of_the_many_steps_that_followed_it(self):
        steps = [
            message
            for index in range(20)
            for message in (
                AIMessage("", id=f"a{index}", tool_calls=[{"id": f"t{index}", "name": "foo", "args": {}}]),
                ToolMessage(f"result {index} " * 20, id=f"r{index}", tool_call_id=f"t{index}"),
            )
        ]
        model = _RecordingSummaryModel()
        settings = _settings(["summarization"], budget=500)
        await _reduced([HumanMessage("the question", id="q"), *steps, HumanMessage("now", id="n")], model, settings)
        [sent] = model.prompts
        assert "the question" in sent
        assert "result 19" in sent
        assert "result 0 " not in sent

    async def test_a_short_thread_with_a_large_reported_use_is_left_as_it_is(self):
        def reported(text, message_id):
            return AIMessage(
                text,
                id=message_id,
                response_metadata={"model_provider": "openai"},
                usage_metadata={"input_tokens": 90_000, "output_tokens": 1, "total_tokens": 90_001},
            )

        model = _RecordingSummaryModel()
        history = [HumanMessage("hi", id="1"), reported("hello", "2"), HumanMessage("and?", id="3")]
        with patch.object(FakeListChatModel, "_get_ls_params", return_value={"ls_provider": "openai"}):
            assert await _reduced(history, model, _settings(["summarization"])) is None
        assert model.prompts == []

    async def test_a_history_clearing_brings_under_the_trigger_makes_no_summary_call(self):
        model = _RecordingSummaryModel()
        history = _tool_heavy_history()
        settings = _settings(["context_editing", "summarization"], trigger=170)
        reduced = await _reduced(history, model, settings)
        [_editing, summarizing] = await context_overflow_middlewares(model, settings=settings)
        left = await summarizing.abefore_model({"messages": history}, Runtime())
        assert reduced is not None
        assert [message.content for message in reduced if isinstance(message, ToolMessage)] == ["[cleared]", "Y" * 400]
        assert left is None
        assert model.prompts == []

    async def test_a_history_clearing_leaves_over_the_trigger_is_summarized(self):
        model = _RecordingSummaryModel()
        settings = _settings(["context_editing", "summarization"], trigger=100)
        await _reduced(_tool_heavy_history(), model, settings)
        assert len(model.prompts) == 1


class TestAFileInTheHistory:
    """A file is counted at a fixed cost, never by its encoded text."""

    async def test_the_loop_clears_no_result_for_it(self):
        history = _history_with_a_large_file()
        sent = []

        async def answer(request):
            sent.extend(request.messages)
            return ModelResponse(result=[AIMessage("done")])

        settings = _settings(["context_editing"], clear_at=1000)
        [editing] = await context_overflow_middlewares(_summary_model(), settings=settings)
        await editing.awrap_model_call(ModelRequest(model=_summary_model(), messages=history), answer)
        assert [message.content for message in sent] == [message.content for message in history]

    async def test_a_raw_graph_clears_no_result_for_it(self):
        settings = _settings(["context_editing"], clear_at=1000)
        assert await _reduced(_history_with_a_large_file(), _summary_model(), settings) is None

    async def test_it_alone_brings_no_summary(self):
        model = _RecordingSummaryModel()
        settings = _settings(["summarization"], trigger=1000)
        assert await _reduced(_history_with_a_large_file(), model, settings) is None
        assert model.prompts == []
