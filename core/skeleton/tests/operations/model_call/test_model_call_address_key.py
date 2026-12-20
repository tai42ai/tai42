"""A model call that sets its own address or proxy is sent no key of the deployment's, through the loop's model."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_kit.llm import models
from tai42_kit.llm.settings import LLMSettings
from tai42_kit.net.testing import RoutedReplyServer, StubReply, routed_reply_server

from tai42_skeleton.operations.model_call import prepare
from tai42_skeleton.operations.model_call.prepare import LoopFields

from ._rig import Rig, rig_bound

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
    monkeypatch.setattr(prepare, "get_llm_async", models.get_llm_async)
    monkeypatch.setattr(prepare, "llm_settings", lambda: LLMSettings(model="m", api_key=SecretStr(_DEPLOYMENT_KEY)))
    monkeypatch.setenv("OPENAI_API_KEY", _HOST_KEY)
    with routed_reply_server(_chat_completion) as running:
        models._cached_llm.cache_clear()
        yield running
        models._cached_llm.cache_clear()


def _fields(llm_kwargs: dict[str, str]) -> LoopFields:
    return LoopFields(
        llm_provider="openai",
        llm_kwargs=llm_kwargs,
        instructions="",
        response_format=None,
        tools=None,
        presets=[],
        max_steps=1,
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
