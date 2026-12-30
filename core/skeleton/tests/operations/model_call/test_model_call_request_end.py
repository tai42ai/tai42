"""A provider that answers and says it ended the answer in an error, or takes too long: at the doors that ask it."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_kit.llm import call_model, models
from tai42_kit.llm.settings import LLMSettings
from tai42_kit.net.testing import StubReply, routed_reply_server

from tai42_skeleton.operations.model_call.errors import ProviderRefusalError
from tai42_skeleton.tools.sampling_bridge import platform_sample

from ._rig import DURABLE, Rig, RigTool, rig_bound

_CALL = {"id": "c1", "type": "function", "function": {"name": "clock", "arguments": "{}"}}
_ENDED = "openai ended the model's answer in an error"


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    """The rig, its model the kit's own of an OpenAI-shaped server."""
    with rig_bound(monkeypatch) as bound:
        monkeypatch.setattr(call_model, "get_llm_async", models.get_llm_async)
        models._cached_llm.cache_clear()
        yield bound
        models._cached_llm.cache_clear()


def _ends_in_an_error(message: dict[str, Any]) -> Any:
    def answer(_request: dict[str, Any]) -> StubReply:
        body = {
            "id": "r1",
            "object": "chat.completion",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": "error"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(body)

    return answer


@pytest.mark.parametrize(
    "message",
    [{"content": ""}, {"content": "The first half."}, {"content": None, "tool_calls": [_CALL]}],
    ids=["empty", "half a text", "a tool call"],
)
async def test_an_answer_the_provider_ended_in_an_error_ends_the_call_with_a_refusal_that_says_so(
    rig: Rig, message: dict[str, Any]
) -> None:
    ran: list[dict[str, Any]] = []
    rig.tools.add(RigTool(name="clock", run=lambda **arguments: ran.append(arguments)))
    with routed_reply_server(_ends_in_an_error(message)) as server, pytest.raises(ProviderRefusalError) as raised:
        await rig.call(
            input={"text": "hi"},
            tools=["clock"],
            llm_provider="openai",
            llm_kwargs={"model": "m", "base_url": f"{server.base_url}/v1", "api_key": "k"},
            thread="t",
            checkpoint_provider=DURABLE,
        )

    assert (raised.value.code, raised.value.message.endswith(_ENDED)) == ("provider_error", True)
    assert ran == []
    assert len(server.requests) == 1
    assert rig.lines() == [("human", "hi")]


@pytest.mark.usefixtures("rig")
async def test_a_sample_the_provider_ended_in_an_error_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with routed_reply_server(_ends_in_an_error({"content": "The first half."})) as server:
        deployment = LLMSettings.model_validate({"model": "m", "base_url": f"{server.base_url}/v1", "api_key": "k"})
        monkeypatch.setattr(call_model, "llm_settings", lambda: deployment)
        with pytest.raises(Exception, match=f"^{_ENDED}$"):
            await platform_sample("hi")
