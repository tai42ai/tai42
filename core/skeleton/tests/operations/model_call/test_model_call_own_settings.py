"""A model call's own settings: laid over the installation's as the call is prepared, refused before anything is
written, and kept by a pause for its resume."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.llm import call_model, models
from tai42_kit.llm.middleware.trimming import TrimmingBudgetTooSmallError
from tai42_kit.llm.settings import (
    ContextOverflowEffective,
    ContextOverflowOwn,
    ThreadRetentionOwn,
    context_overflow_settings,
    summarization_middleware_settings,
    trimming_middleware_settings,
)
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.render import render_templated_text

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call import operation, run
from tai42_skeleton.operations.model_call.errors import ProviderRefusalError, StructuredOutputSpentError
from tai42_skeleton.operations.model_call.input import ModelCallArguments
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.model_call.prepare import LoopParts, prepare_call

from ..._fakes.memory_resource_manager import resource_manager_holding
from ..._fakes.scripted_chat import ScriptedChatModel, answer, call
from ._rig import DURABLE, Rig, RigTool, asking_tool, on_the_platform, rig_bound

_STORED_PROMPT = "summary-prompt"
_READING: dict[str, Any] = {"title": "Reading", "type": "object", "properties": {"value": {"type": "integer"}}}


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch, {_STORED_PROMPT: "Sum up {{ '{{ this }}' }} for {{ reader }}."}) as bound:
        yield bound


async def _parts(rig: Rig, **own: Any) -> LoopParts:
    rig.script()
    return (await prepare_call(ModelCallArguments.model_validate({"input": {"text": "hi"}, **own}))).parts


async def test_a_call_that_sets_nothing_of_its_own_runs_on_the_installations(rig: Rig) -> None:
    assert (await _parts(rig)).context_overflow == ContextOverflowEffective.installation()


async def test_a_value_the_call_sets_wins_and_every_other_is_the_installations(rig: Rig) -> None:
    own = {"methods": ["summarization"], "trimming": {"max_tokens": 77}, "summarization": {"trigger_tokens": 9}}

    context = (await _parts(rig, context_overflow=own)).context_overflow

    assert context.context_overflow.methods == ["summarization"] != context_overflow_settings().methods
    assert context.trimming == trimming_middleware_settings().model_copy(update={"max_tokens": 77})
    assert context.summarization == summarization_middleware_settings().model_copy(update={"trigger_tokens": 9})


async def test_the_loop_trims_by_the_calls_own_budget(rig: Rig) -> None:
    rig.script(answer("within the installation's budget"))
    assert await rig.call(input={"text": "hi"}) == "within the installation's budget"

    rig.script(answer("never asked"))
    with pytest.raises(TrimmingBudgetTooSmallError):
        await rig.call(input={"text": "hi"}, context_overflow={"trimming": {"max_tokens": 1}})


@pytest.mark.parametrize(("own", "requests"), [({}, 4), ({"structured_output_retries": 0}, 1)])
async def test_the_model_is_asked_again_as_often_as_the_call_says(rig: Rig, own: dict[str, Any], requests: int) -> None:
    model = rig.script(*[answer("no tool") for _ in range(10)])
    with pytest.raises(StructuredOutputSpentError):
        await rig.call(input={"text": "read"}, response_format=_READING, **own)
    assert len(model.sent) == requests


@pytest.mark.parametrize(
    ("own", "refusal"),
    [
        pytest.param({"methods": ["trimming", "summarization"]}, "trimming", id="methods that do not compose"),
        pytest.param({"trimming": {"strategy": "first", "start_on": "human"}}, "START_ON", id="a start_on with first"),
        pytest.param(
            {"summarization": {"summary_prompt": {"id": "gone"}}},
            r"^context_overflow\.summarization\.summary_prompt .*gone",
            id="a prompt that is not stored",
        ),
    ],
)
async def test_own_context_settings_that_cannot_serve_are_refused_before_anything_is_written(
    rig: Rig, own: dict[str, Any], refusal: str
) -> None:
    model = rig.script(answer("never"))

    with pytest.raises(BadRequestError, match=refusal):
        await rig.call(input={"text": "hi"}, thread="t", context_overflow=own)

    assert model.sent == []
    assert rig.active == []
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


async def test_a_resume_builds_the_loop_of_the_paused_call_with_the_stored_prompt_gone(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[dict[str, Any]] = []
    build = run.build_model_loop

    async def _recorded(*args: Any, **kwargs: Any) -> Any:
        built.append(kwargs)
        return await build(*args, **kwargs)

    monkeypatch.setattr(run, "build_model_loop", _recorded)
    rig.tools.add(asking_tool("q1"))
    rig.tools.add(RigTool(name="look", run=lambda: "seen"))
    rig.script(call("ask"))
    prompt = {"id": _STORED_PROMPT, "kwargs": {"reader": "Ada"}}
    paused = await rig.call(
        input={"text": "go"},
        thread="t",
        checkpoint_provider=DURABLE,
        tools=["ask", "look"],
        stop_after_tools=["look"],
        context_overflow={
            "methods": ["summarization"],
            "trimming": {"end_on": ["human", "tool"]},
            "summarization": {"keep_messages": 3, "summary_prompt": prompt},
        },
    )
    assert isinstance(paused, SuspendedInteraction)
    monkeypatch.setattr(tai42_app.storage, "resource_manager", resource_manager_holding({}))
    rig.script(answer("blue it is"))

    assert await resume_model_call("q1", "blue") == "blue it is"

    first, resumed = built
    assert resumed["context_overflow"] == first["context_overflow"]
    assert resumed["stop_after"] == first["stop_after"] == ["look"]
    summarization = resumed["context_overflow"].summarization
    assert summarization.keep_messages == 3
    assert await render_templated_text(summarization.summary_prompt) == "Sum up {{ this }} for Ada."


def _summarized_by(model: str) -> dict[str, Any]:
    return {"methods": ["summarization"], "summarization": {"model": model, "trigger_tokens": 100, "keep_messages": 1}}


async def test_a_call_whose_settings_name_no_summary_model_builds_none(rig: Rig) -> None:
    parts = await _parts(rig, context_overflow={"methods": ["summarization"]})

    assert parts.summary_llm is None
    assert len(rig.built_from) == 1


@pytest.mark.parametrize(
    ("provider", "names_the_chats"),
    [
        ("openai", {"model": "chat"}),
        ("openai", {"model_name": "chat"}),
        ("mistral", {"model_kwargs": {"model": "chat"}}),
    ],
    ids=["its name", "another name of it", "inside model_kwargs"],
)
async def test_the_summary_model_is_the_chats_with_the_name_in_place_of_its_own(
    rig: Rig, provider: str, names_the_chats: dict[str, Any]
) -> None:
    summary = rig.script()
    rig.models.insert(0, chat := ScriptedChatModel([]))
    connection = {"base_url": "http://chat.example", "api_key": "chat-key", "temperature": 0.5}
    arguments = {
        "input": {"text": "hi"},
        "llm_provider": provider,
        "llm_kwargs": {**connection, **names_the_chats},
        "context_overflow": _summarized_by("small"),
    }

    parts = (await prepare_call(ModelCallArguments.model_validate(arguments))).parts

    assert (parts.llm, parts.summary_llm) == (chat, summary)
    (chats_provider, chats), (summarys_provider, summarys) = rig.built_from
    assert chats_provider == summarys_provider == provider
    assert summarys["model"] == "small"
    for given in (chats, summarys):
        for name in ("model", "model_name", "model_kwargs"):
            given.pop(name, None)
    assert summarys == chats
    assert summarys.items() >= connection.items()


async def test_the_installations_summary_model_gives_way_to_the_calls_own(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_MODEL", "installed")
    reset_all_settings()
    try:
        for own in ({}, {"summarization": {"model": "small"}}):
            rig.script()
            await _parts(rig, context_overflow={"methods": ["summarization"], **own})
    finally:
        monkeypatch.delenv("SUMMARIZATION_MIDDLEWARE_MODEL")
        reset_all_settings()

    assert [settings["model"] for _, settings in rig.built_from[1::2]] == ["installed", "small"]


async def test_a_summary_model_that_does_not_take_the_chats_effort_refuses_only_a_call_that_summarizes(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)
    chat = {"model": "gpt-5.4-mini", "api_key": "k", "reasoning_effort": "xhigh"}
    named = {"summarization": {"model": "gpt-5.1"}}

    async def _prepared(methods: list[str]) -> LoopParts:
        own = {"methods": methods, **named}
        return await _parts(rig, llm_provider="openai", llm_kwargs=chat, context_overflow=own)

    assert (await _prepared(["trimming"])).summary_llm is None
    with pytest.raises(BadRequestError, match="reasoning_effort"):
        await _prepared(["summarization"])


async def test_the_summary_model_writes_the_summary_and_the_chats_the_answer(rig: Rig) -> None:
    rig.script(answer("noted"))
    await rig.call(input={"text": "long " * 200}, thread="t")
    chat, summary = rig.script(answer("continued")), rig.script(answer("in short"))

    said = await rig.call(input={"text": "go on"}, thread="t", context_overflow=_summarized_by("small"))

    assert said == "continued"
    assert (len(chat.sent), len(summary.sent)) == (1, 1)
    assert "in short" in "".join(message.text for message in chat.sent[0])


async def test_a_summary_model_the_provider_refuses_ends_the_call_in_the_providers_refusal(rig: Rig) -> None:
    rig.script(answer("noted"))
    await rig.call(input={"text": "long " * 200}, thread="t")
    chat = rig.script(answer("never"))
    # The library asks for a summary up to three times.
    rig.script(*[RuntimeError("no model named small")] * 3)

    with pytest.raises(ProviderRefusalError, match="no model named small"):
        await rig.call(input={"text": "go on"}, thread="t", context_overflow=_summarized_by("small"))

    assert chat.sent == []


async def test_a_resume_builds_the_paused_calls_summary_model(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    rig.script()
    paused = await rig.call(
        input={"text": "long " * 200},
        thread="t",
        checkpoint_provider=DURABLE,
        tools=["ask"],
        llm_kwargs={"model": "chat", "temperature": 0.5},
        context_overflow={
            "methods": ["summarization"],
            "summarization": {"model": "small", "trigger_tokens": 300, "keep_messages": 2},
        },
    )
    assert isinstance(paused, SuspendedInteraction)
    rig.script(answer("blue it is"))
    summary = rig.script(answer("in short"))

    assert await resume_model_call("q1", "blue " * 200) == "blue it is"

    assert len(summary.sent) == 1
    assert rig.built_from[2:] == rig.built_from[:2]
    assert rig.built_from[3][1]["model"] == "small"


async def test_a_resume_asks_again_as_often_as_the_paused_call_said(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    await rig.call(
        input={"text": "go"},
        thread="t",
        checkpoint_provider=DURABLE,
        tools=["ask"],
        response_format=_READING,
        structured_output_retries=0,
    )
    model = rig.script(*[answer("no tool") for _ in range(10)])

    await resume_model_call("q1", "blue")

    assert len(model.sent) == 1


@pytest.mark.usefixtures("preset_use_admitted", "door_context", "preset_manager_restored")
async def test_the_tool_face_hands_the_call_each_setting_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[ModelCallArguments] = []

    async def _run(arguments: ModelCallArguments) -> str:
        ran.append(arguments)
        return "done"

    monkeypatch.setattr(operation, "run_model_call", _run)
    own = {
        "stop_after_tools": ["look"],
        "structured_output_retries": 0,
        "context_overflow": {"trimming": {"max_tokens": 77}},
        "thread_retention": {"waiting_minutes": 90},
    }
    async with on_the_platform(monkeypatch) as app:
        await app.tools.run_tool("model_call", {"input": {"text": "hi"}, **own})

    [arguments] = ran
    assert arguments.stop_after_tools == ["look"]
    assert arguments.structured_output_retries == 0
    assert arguments.context_overflow == ContextOverflowOwn.model_validate(own["context_overflow"])
    assert arguments.thread_retention == ThreadRetentionOwn(waiting_minutes=90)
