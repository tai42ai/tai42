"""Sampling fallback: ``ctx.sample()`` from an in-process
caller (no client sampling capability) falls back to the platform LLM, and the
fallback is explicit and logged, never silent."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import pytest
from fastmcp.server.context import Context, set_context
from fastmcp.server.sampling import SamplingResult
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from mcp.types import SamplingMessage, TextContent

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import context_bridge, sampling_bridge

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")


class _FakeModel:
    """Records the settings it was built with and the messages it was invoked with; returns a fixed reply."""

    def __init__(self, reply: str | list[str | dict[str, Any]]) -> None:
        self.reply = reply
        self.invoked: list = []
        self.built_with: dict[str, Any] | None = None

    async def build(self, **settings: Any) -> _FakeModel:
        self.built_with = settings
        return self

    async def ainvoke(self, messages, config=None):
        self.invoked.append(messages)
        return AIMessage(content=self.reply)


def _patch_model(monkeypatch, reply: str | list[str | dict[str, Any]]) -> _FakeModel:
    model = _FakeModel(reply)
    monkeypatch.setattr(sampling_bridge, "platform_llm", model.build)
    return model


def _record_builds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any], int]]:
    """Each chat model built from now on: its provider, its settings and the thread that builds it."""
    from tai42_kit.llm import models

    builds: list[tuple[str, dict[str, Any], int]] = []

    def build(provider: str, **kwargs: Any) -> _FakeModel:
        builds.append((provider, kwargs, threading.get_ident()))
        return _FakeModel("ok")

    monkeypatch.setattr(models, "_build_llm", build)
    return builds


def test_a_sample_naming_no_temperature_sends_none_where_the_deployment_sets_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builds = _record_builds(monkeypatch)

    asyncio.run(sampling_bridge.platform_sample("hi", max_tokens=64))

    [(provider, settings, _)] = builds
    assert (provider, settings) == ("openai", {"model": "gpt-4o", "max_tokens": 64})


def test_a_sample_naming_no_temperature_takes_the_deployments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TEMPERATURE", "0.2")
    builds = _record_builds(monkeypatch)

    asyncio.run(sampling_bridge.platform_sample("hi", max_tokens=64))

    [(_, settings, _)] = builds
    assert settings["temperature"] == 0.2


def test_a_samples_model_is_built_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    builds = _record_builds(monkeypatch)

    asyncio.run(sampling_bridge.platform_sample("hi", max_tokens=64))

    [(_, _, thread)] = builds
    assert thread != threading.get_ident()


def _use_provider(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    for name, value in {
        "LLM_PROVIDER_LLM": provider,
        "LLM_MODEL": "m",
        "LLM_API_KEY": "k",
        "LLM_MAX_TOKENS": "9000",
        "LLM_TEMPERATURE": "0.9",
    }.items():
        monkeypatch.setenv(name, value)


def _sampled_model(monkeypatch: pytest.MonkeyPatch, provider: str) -> Any:
    """The model a sample of 64 tokens at 0.2 is sent to under ``provider``; the call itself is recorded, not made."""
    from langchain_core.language_models import BaseChatModel

    _use_provider(monkeypatch, provider)
    called: list[tuple[Any, dict[str, Any]]] = []

    async def ainvoke(self: Any, messages: Any, config: Any = None, **kwargs: Any) -> AIMessage:
        called.append((self, kwargs))
        return AIMessage(content="ok")

    monkeypatch.setattr(BaseChatModel, "ainvoke", ainvoke)
    asyncio.run(sampling_bridge.platform_sample("hi", max_tokens=64, temperature=0.2))
    [(model, call_arguments)] = called
    assert call_arguments == {}
    return model


def test_a_sample_on_google_is_limited_under_googles_own_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _sampled_model(monkeypatch, "google")

    assert (model.max_output_tokens, model.temperature) == (64, 0.2)


def test_a_sample_on_ollama_is_limited_under_ollamas_own_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _sampled_model(monkeypatch, "ollama")

    assert (model.num_predict, model.temperature) == (64, 0.2)


def test_platform_sample_returns_text_and_logs_fallback(monkeypatch, caplog):
    _patch_model(monkeypatch, "the answer")

    with caplog.at_level(logging.INFO):
        out = asyncio.run(sampling_bridge.platform_sample("What is up?"))

    assert out == "the answer"
    # Explicit, logged fallback — never a silent substitution.
    assert any("falling back to the platform LLM" in r.message for r in caplog.records)


def test_platform_sample_passes_system_prompt_and_params(monkeypatch):
    model = _patch_model(monkeypatch, "ok")

    asyncio.run(sampling_bridge.platform_sample("hi", system_prompt="be terse", temperature=0.2, max_tokens=64))

    assert model.built_with == {"temperature": 0.2, "max_tokens": 64}
    kinds = [type(m).__name__ for m in model.invoked[0]]
    assert kinds == ["SystemMessage", "HumanMessage"]


def test_platform_sample_forwards_sampling_messages(monkeypatch):
    model = _patch_model(monkeypatch, "ok")
    msgs = [
        SamplingMessage(role="user", content=TextContent(type="text", text="q")),
        SamplingMessage(role="assistant", content=TextContent(type="text", text="a")),
    ]

    asyncio.run(sampling_bridge.platform_sample(msgs))

    kinds = [type(m).__name__ for m in model.invoked[0]]
    assert kinds == ["HumanMessage", "AIMessage"]


def test_platform_sample_rejects_tools_and_result_type(monkeypatch):
    _patch_model(monkeypatch, "x")
    with pytest.raises(NotImplementedError, match="tool loop"):
        asyncio.run(sampling_bridge.platform_sample("hi", tools=[lambda: None]))
    with pytest.raises(NotImplementedError, match="structured result_type"):
        asyncio.run(sampling_bridge.platform_sample("hi", result_type=int))


def test_bridge_context_sample_wraps_result(monkeypatch):
    _patch_model(monkeypatch, "wrapped")
    ctx = context_bridge.PlatformBridgeContext(fastmcp=app.fastmcp)

    result = asyncio.run(ctx.sample("hello"))

    assert isinstance(result, SamplingResult)
    assert result.text == "wrapped"
    assert result.result == "wrapped"


def test_an_active_client_context_skips_platform_sample(monkeypatch):
    # A sampling-capable client already established a context, which bridge_context
    # stands for, so ctx.sample() resolves in-client and never falls back to
    # the platform LLM. If bridge_context is ever invoked, its platform_llm is a
    # spy that fails loudly rather than being silently reached.
    monkeypatch.setattr(
        sampling_bridge,
        "platform_llm",
        lambda **_settings: pytest.fail("platform LLM must not be built when a client context is active"),
    )
    real = Context(fastmcp=app.fastmcp)

    async def go() -> None:
        from fastmcp.server.dependencies import get_context

        with set_context(real), context_bridge.bridge_context(app.fastmcp):
            active = get_context()
            # The client's context wins — not the platform bridge whose
            # .sample() would fall back to platform_sample / the platform LLM.
            assert isinstance(active, context_bridge.LiveClientContext)
            # Its sample is the native client path, not the bridge override, so the
            # platform fallback is bypassed by construction.
            assert type(active).sample is Context.sample

    asyncio.run(go())


def test_platform_sample_asks_for_the_token_cap_when_no_max(monkeypatch):
    # No caller max_tokens -> the settings-backed cap is the limit, so
    # the platform fallback is never an unbounded generation.
    from tai42_skeleton.tools.sampling_settings import SamplingSettings

    model = _patch_model(monkeypatch, "ok")
    monkeypatch.setattr(sampling_bridge, "sampling_settings", lambda: SamplingSettings(max_tokens_per_call=1234))

    asyncio.run(sampling_bridge.platform_sample("hi"))

    assert model.built_with == {"max_tokens": 1234, "temperature": None}


def test_a_sample_naming_no_limit_asks_for_what_the_default_model_may_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.tools.sampling_settings import SamplingSettings

    monkeypatch.delenv("TAI_SAMPLING_MAX_TOKENS_PER_CALL", raising=False)
    model = _patch_model(monkeypatch, "ok")
    monkeypatch.setattr(sampling_bridge, "sampling_settings", SamplingSettings)

    asyncio.run(sampling_bridge.platform_sample("hi"))

    assert model.built_with is not None
    assert model.built_with["max_tokens"] == 16384


def test_an_answer_given_as_text_blocks_is_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_model(monkeypatch, ["four", {"type": "text", "text": "ty-two"}])

    assert asyncio.run(sampling_bridge.platform_sample("hi")) == "fourty-two"


def test_an_answer_holding_a_block_that_is_no_text_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_model(monkeypatch, [{"type": "text", "text": "see"}, {"type": "image_url", "image_url": {"url": "u"}}])

    with pytest.raises(TypeError, match=r"non-text content \(image_url\)"):
        asyncio.run(sampling_bridge.platform_sample("hi"))


def test_platform_sample_over_cap_raises_naming_env_var(monkeypatch):
    # A caller asking for more than the cap is refused loudly, never silently
    # clamped.
    from tai42_skeleton.tools.sampling_settings import SamplingSettings

    _patch_model(monkeypatch, "ok")
    monkeypatch.setattr(sampling_bridge, "sampling_settings", lambda: SamplingSettings(max_tokens_per_call=100))

    with pytest.raises(ValueError, match="TAI_SAMPLING_MAX_TOKENS_PER_CALL"):
        asyncio.run(sampling_bridge.platform_sample("hi", max_tokens=101))


def test_bridge_context_sample_call_budget(monkeypatch):
    # The per-invocation call budget bounds how many ctx.sample() calls one tool
    # invocation may make; the (budget+1)th is refused loudly.
    from tai42_skeleton.tools.sampling_settings import SamplingSettings

    async def fake_sample(*args, **kwargs):
        return "text"

    monkeypatch.setattr(context_bridge, "platform_sample", fake_sample)
    monkeypatch.setattr(context_bridge, "sampling_settings", lambda: SamplingSettings(max_calls_per_invocation=2))
    ctx = context_bridge.PlatformBridgeContext(fastmcp=app.fastmcp)

    async def go() -> None:
        await ctx.sample("one")
        await ctx.sample("two")
        with pytest.raises(RuntimeError, match="TAI_SAMPLING_MAX_CALLS_PER_INVOCATION"):
            await ctx.sample("three")

    asyncio.run(go())


def test_each_nested_call_has_its_own_sampling_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_model(monkeypatch, "ok")

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def ask_once(ctx: Context) -> str:
                """Samples once."""
                return (await ctx.sample("hi")).text or ""

            @app.tools.tool(force=True)
            async def ask_many(ctx: Context) -> int:
                """Runs the sampling tool 25 times, then samples itself."""
                answers = [await app.tools.run_tool("ask_once", {}) for _ in range(25)]
                await ctx.sample("done?")
                return len(answers)

            assert await app.tools.run_tool("ask_many", {}) == 25

    asyncio.run(run())


def test_a_second_sample_built_on_the_first_ones_history_holds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _patch_model(monkeypatch, "four")
    ctx = context_bridge.PlatformBridgeContext(fastmcp=app.fastmcp)

    async def go() -> None:
        first = await ctx.sample("two and two?")
        await ctx.sample([*first.history, "and one more?"])

    asyncio.run(go())

    assert [(message.type, message.content) for message in model.invoked[1]] == [
        ("human", "two and two?"),
        ("ai", "four"),
        ("human", "and one more?"),
    ]


def test_a_second_sample_built_on_a_first_that_said_nothing_leaves_it_out(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _patch_model(monkeypatch, "")
    ctx = context_bridge.PlatformBridgeContext(fastmcp=app.fastmcp)

    async def go() -> None:
        first = await ctx.sample("two and two?")
        model.reply = "four"
        await ctx.sample([*first.history, "two and two, please?"])

    asyncio.run(go())

    assert [(message.type, message.content) for message in model.invoked[1]] == [
        ("human", "two and two?"),
        ("human", "two and two, please?"),
    ]


def test_a_tool_that_logs_and_keeps_state_runs_in_process(caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def add_step(ctx: Context) -> str:
                """Adds a step to the state of the run that calls it."""
                await ctx.set_state("steps", [*(await ctx.get_state("steps") or []), "nested"])
                return ctx.session_id

            @app.tools.tool(force=True)
            async def work(ctx: Context) -> list[str]:
                """Logs, and keeps state across its own steps and the tools it calls."""
                assert await ctx.get_state("steps") is None
                await ctx.info("working", extra={"name": "first"})
                await ctx.log("odd", level="notice", logger_name="steps")
                await ctx.warning("slow")
                await ctx.set_state("steps", ["own"])
                assert await app.tools.run_tool("add_step", {}) == ctx.session_id
                steps = await ctx.get_state("steps")
                await ctx.delete_state("steps")
                assert await ctx.get_state("steps") is None
                await ctx.set_state("steps", ["left behind"])
                return steps

            with caplog.at_level(logging.INFO, logger=context_bridge.__name__):
                assert await app.tools.run_tool("work", {}) == ["own", "nested"]
                # Another run starts with no state of the last one.
                assert await app.tools.run_tool("work", {}) == ["own", "nested"]

    asyncio.run(run())
    lines = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == context_bridge.__name__]
    assert lines[:3] == [
        (logging.INFO, "tool log: working {'name': 'first'}"),
        (logging.INFO, "tool log (steps): odd"),
        (logging.WARNING, "tool log: slow"),
    ]


def test_run_tool_sample_falls_back_to_platform_llm(monkeypatch, caplog):
    _patch_model(monkeypatch, "42 apples")

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def summarize(ctx: Context) -> str:
                """A tool that asks its caller's LLM to sample."""
                res = await ctx.sample("How many apples?")
                assert res.text is not None
                return res.text

            with caplog.at_level(logging.INFO):
                out = await app.tools.run_tool("summarize", {})
            assert out == "42 apples"
            assert any("falling back to the platform LLM" in r.message for r in caplog.records)

    asyncio.run(run())


def test_a_sample_on_the_platform_model_reports_its_usage_on_the_dispatchs_row(monkeypatch):
    model = GenericFakeChatModel(
        messages=iter(
            [AIMessage(content="42", usage_metadata={"input_tokens": 9, "output_tokens": 2, "total_tokens": 11})]
        )
    )

    async def platform_llm(**_settings: Any) -> GenericFakeChatModel:
        return model

    monkeypatch.setattr(sampling_bridge, "platform_llm", platform_llm)
    store = install_run_index_store(monkeypatch, RecordingRunIndexStore())

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):

            @app.tools.tool(force=True)
            async def count(ctx: Context) -> str:
                """A tool that asks its caller's LLM to sample."""
                res = await ctx.sample("How many?")
                assert res.text is not None
                return res.text

            assert await app.tools.run_tool("count", {}) == "42"

    asyncio.run(run())
    [usage] = [terminal["usage"] for terminal in store.terminals]
    assert (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (9, 2, None)
