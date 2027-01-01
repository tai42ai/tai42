"""A model call that sets its own address or proxy is sent no key of the deployment's, through the loop's model."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.tools import RetryLevel
from tai42_kit.llm import call_model, models
from tai42_kit.llm.settings import LLMSettings, llm_settings
from tai42_kit.net.testing import RoutedReplyServer, StubReply, routed_reply_server
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.model_call import prepare
from tai42_skeleton.operations.model_call.input import ModelCallArguments
from tai42_skeleton.operations.model_call.prepare import LoopFields
from tai42_skeleton.operations.model_call.run import pause_identity
from tai42_skeleton.operations.model_call.thread_store import CallThread

from ._rig import DURABLE, Rig, rig_bound

_DEPLOYMENT_KEY = "deployment-key"
_HOST_KEY = "host-key"
_REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _chat_completion(_request: dict[str, Any]) -> StubReply:
    return 200, {"Content-Type": "application/json"}, json.dumps(_REPLY)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[RoutedReplyServer]:
    """A local chat-completions server that needs no key and records each request."""
    monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)
    monkeypatch.setattr(call_model, "llm_settings", lambda: LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY)))
    monkeypatch.setenv("OPENAI_API_KEY", _HOST_KEY)
    with routed_reply_server(_chat_completion) as running:
        models._cached_llm.cache_clear()
        yield running
        models._cached_llm.cache_clear()


def _fields(llm_kwargs: dict[str, str], llm_provider: str = "openai") -> LoopFields:
    return LoopFields(
        llm_provider=llm_provider,
        llm_kwargs=llm_kwargs,
        instructions="",
        response_format=None,
        tools=None,
        presets=[],
        retry=RetryLevel.NEVER_REACHED,
        stop_after_tools=[],
        structured_output_retries=None,
        max_steps=1,
        context_overflow=None,
        thread_retention=None,
        system_content_kwargs=None,
    )


@pytest.mark.usefixtures("rig")
async def test_a_call_naming_an_address_and_no_key_sends_no_key_of_the_deployment(server: RoutedReplyServer) -> None:
    parts = await prepare.build_loop_parts(_fields({"base_url": f"{server.base_url}/v1"}))
    answer = await parts.llm.ainvoke("hello")
    assert answer.text == "hi"
    sent = list(server.requests[0]["headers"].values())
    assert [value for value in sent if _DEPLOYMENT_KEY in value or _HOST_KEY in value] == []


@pytest.mark.usefixtures("rig")
async def test_a_callers_own_key_reaches_its_address(server: RoutedReplyServer) -> None:
    parts = await prepare.build_loop_parts(_fields({"base_url": f"{server.base_url}/v1", "api_key": "caller-key"}))
    await parts.llm.ainvoke("hello")
    assert server.requests[0]["headers"]["authorization"] == "Bearer caller-key"


@pytest.mark.usefixtures("rig")
async def test_a_call_through_its_own_proxy_sends_no_key_of_the_deployment(server: RoutedReplyServer) -> None:
    # The server, as the call's proxy, receives the request for the caller's own address.
    parts = await prepare.build_loop_parts(
        _fields({"base_url": "http://caller.invalid/v1", "openai_proxy": server.base_url})
    )
    assert (await parts.llm.ainvoke("hello")).text == "hi"
    assert server.requests[0]["headers"]["host"] == "caller.invalid"
    sent = list(server.requests[0]["headers"].values())
    assert [value for value in sent if _DEPLOYMENT_KEY in value or _HOST_KEY in value] == []


@pytest.mark.usefixtures("rig")
async def test_a_call_naming_another_provider_than_the_deployments_sends_that_providers_own_key(
    monkeypatch: pytest.MonkeyPatch, server: RoutedReplyServer
) -> None:
    deployment = LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY), base_url="http://deployment.invalid/v1")
    monkeypatch.setattr(call_model, "llm_settings", lambda: deployment)
    monkeypatch.setenv("XAI_API_KEY", "xai-host-key")
    monkeypatch.setenv("XAI_API_BASE", f"{server.base_url}/v1")
    parts = await prepare.build_loop_parts(_fields({}, llm_provider="xai"))
    assert (await parts.llm.ainvoke("hello")).text == "hi"
    assert server.requests[0]["headers"]["authorization"] == "Bearer xai-host-key"


_ANTHROPIC_REPLY = {
    "id": "m1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def _message(_request: dict[str, Any]) -> StubReply:
    return 200, {"Content-Type": "application/json"}, json.dumps(_ANTHROPIC_REPLY)


@pytest.fixture
def anthropic_server() -> Iterator[RoutedReplyServer]:
    """A local messages server that needs no key and records each request."""
    with routed_reply_server(_message) as running:
        yield running


def _select(monkeypatch: pytest.MonkeyPatch, provider: str, model: str, base_url: str) -> None:
    """Switch the deployment to ``provider`` at ``base_url``, its key named after it, as a live reload does."""
    monkeypatch.setenv("LLM_PROVIDER_LLM", provider)
    monkeypatch.setenv("LLM_MODEL", model)
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_API_KEY", f"{provider}-deployment-key")
    reset_all_settings()


@pytest.mark.usefixtures("rig")
async def test_a_call_naming_no_provider_runs_and_resumes_on_the_provider_selected_at_its_build(
    monkeypatch: pytest.MonkeyPatch, server: RoutedReplyServer, anthropic_server: RoutedReplyServer
) -> None:
    """The deployment switches from ``openai`` to ``anthropic`` while the call's instructions are rendered, and back
    before the paused call goes on."""
    monkeypatch.setattr(call_model, "llm_settings", llm_settings)
    gateway = f"{server.base_url}/v1"
    rendered = prepare._rendered

    async def switching(field: str, text: Any) -> str:
        _select(monkeypatch, "anthropic", "claude-m", anthropic_server.base_url)
        return await rendered(field, text)

    monkeypatch.setattr(prepare, "_rendered", switching)
    _select(monkeypatch, "openai", "gpt-m", gateway)
    arguments = ModelCallArguments.model_validate({"input": {"text": "hello"}, "instructions": {"content": "be brief"}})
    parts = (await prepare.prepare_call(arguments)).parts
    assert (await parts.llm.ainvoke("hello")).text == "hi"
    [sent] = anthropic_server.requests
    assert (sent["headers"]["x-api-key"], json.loads(sent["body"])["model"]) == ("anthropic-deployment-key", "claude-m")

    thread = CallThread(provider=DURABLE, stored_name="t", given="t")
    kept = pause_identity(parts, thread, None, 0).call
    assert kept["llm_provider"] == "anthropic"
    monkeypatch.setenv("ANTHROPIC_API_KEY", _HOST_KEY)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", anthropic_server.base_url)
    _select(monkeypatch, "openai", "gpt-m", gateway)
    resumed = await prepare.build_loop_parts(LoopFields.model_validate(kept))
    assert (await resumed.llm.ainvoke("hello")).text == "hi"
    assert anthropic_server.requests[1]["headers"]["x-api-key"] == _HOST_KEY
    assert server.requests == []
