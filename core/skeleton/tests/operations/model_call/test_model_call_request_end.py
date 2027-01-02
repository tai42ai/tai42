"""A provider that gives no answer, refuses, or ends its answer in an error: at the doors that ask it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.retry import RetryLevel
from tai42_kit.llm import call_model, models
from tai42_kit.llm.settings import LLMSettings
from tai42_kit.net.testing import StubReply, routed_reply_server
from tai42_kit.time_testing import park_until_blocking

from tai42_skeleton.operations.model_call.errors import ProviderRefusalError
from tai42_skeleton.tools.retry import dispatch_with_retry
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


def _ends(message: dict[str, Any], reason: str = "error") -> Any:
    def answer(_request: dict[str, Any]) -> StubReply:
        body = {
            "id": "r1",
            "object": "chat.completion",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": reason}],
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
    with routed_reply_server(_ends(message)) as server, pytest.raises(ProviderRefusalError) as raised:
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


@contextmanager
def _no_server() -> Iterator[str]:
    """The address of a server that has stopped: it refuses every connection."""
    with routed_reply_server(_ends({"content": ""})) as server:
        address = server.base_url
    yield address


@contextmanager
def _silent_server() -> Iterator[str]:
    """A server that takes a request and gives no answer to it while the test runs."""
    ended = threading.Event()

    def answer(_request: dict[str, Any]) -> StubReply:
        park_until_blocking(ended)
        return 503, {}, ""

    with routed_reply_server(answer) as server:
        try:
            yield server.base_url
        finally:
            ended.set()


@contextmanager
def _answering(reply: Any) -> Iterator[str]:
    with routed_reply_server(reply) as server:
        yield server.base_url


def _refuses(status: int) -> Any:
    return lambda _request: (status, {"Content-Type": "application/json"}, json.dumps({"error": {"message": "no"}}))


@pytest.mark.parametrize(
    ("provider", "state", "attempts"),
    [
        (_no_server, "not_known", 2),
        (_silent_server, "not_known", 2),
        (lambda: _answering(_ends({"content": "The first half."})), "ran", 1),
        (lambda: _answering(_refuses(400)), "ran", 1),
        (lambda: _answering(_refuses(503)), "ran", 1),
    ],
    ids=["no connection", "no answer in time", "ended in an error", "400", "503"],
)
async def test_a_model_call_is_made_once_more_at_not_known_only_where_the_provider_gave_no_answer(
    rig: Rig, provider: Any, state: str, attempts: int
) -> None:
    outcomes: list[dict[str, Any]] = []
    with provider() as address:
        asked = {"model": "m", "base_url": f"{address}/v1", "api_key": "k", "max_retries": 0, "timeout": 0.5}
        with pytest.raises(ProviderRefusalError):
            await dispatch_with_retry(
                "model_call",
                RetryLevel.NOT_KNOWN,
                lambda: rig.call(input={"text": "hi"}, llm_provider="openai", llm_kwargs=asked),
                on_attempt=outcomes.append,
            )

    assert [outcome["state"] for outcome in outcomes] == [state] * attempts


async def test_a_model_call_whose_history_s_summary_got_no_answer_is_made_once_more_at_not_known(rig: Rig) -> None:
    def answer(request: dict[str, Any]) -> StubReply:
        if json.loads(request["body"])["model"] == "small":
            raise ConnectionAbortedError("the connection is dropped with no answer")
        return _ends({"content": None, "tool_calls": [_CALL]}, "tool_calls")(request)

    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    summary = {"model": "small", "trigger_tokens": 1, "keep_messages": 1}
    outcomes: list[dict[str, Any]] = []
    with routed_reply_server(answer) as server:
        asked = {"model": "m", "base_url": f"{server.base_url}/v1", "api_key": "k", "max_retries": 0}
        with pytest.raises(ProviderRefusalError):
            await dispatch_with_retry(
                "model_call",
                RetryLevel.NOT_KNOWN,
                lambda: rig.call(
                    input={"text": "hi"},
                    tools=["clock"],
                    llm_provider="openai",
                    llm_kwargs=asked,
                    context_overflow={"methods": ["summarization"], "summarization": summary},
                ),
                on_attempt=outcomes.append,
            )

    models_asked = [json.loads(request["body"])["model"] for request in server.requests]
    assert (models_asked.count("m"), models_asked[-1]) == (2, "small")
    assert [outcome["state"] for outcome in outcomes] == ["not_known", "not_known"]


@pytest.mark.usefixtures("rig")
async def test_a_sample_the_provider_ended_in_an_error_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with routed_reply_server(_ends({"content": "The first half."})) as server:
        deployment = LLMSettings.model_validate({"model": "m", "base_url": f"{server.base_url}/v1", "api_key": "k"})
        monkeypatch.setattr(call_model, "llm_settings", lambda: deployment)
        with pytest.raises(Exception, match=f"^{_ENDED}$"):
            await platform_sample("hi")
