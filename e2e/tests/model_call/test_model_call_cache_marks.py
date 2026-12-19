"""The cache marks a model call sends, on the provider whose wire takes them.

Over ``model_call_stack`` on the Messages wire of the scripted stub: the system prompt carries the provider's default
mark where the call gives none, the caller's where it gives one, and none where it gives ``{}``; and on a thread the
newest input's mark alone is sent, an earlier input's gone from the request.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import person
from tai42_e2e.stack import TaiStack

from ._model_call_support import called, text_input

pytestmark = pytest.mark.needs("helper:llm", "setting:checkpoint:redis")

_MARK = "cache_control"
_DEFAULT_MARK = {"type": "ephemeral"}
_CALLERS_MARK = {"type": "ephemeral", "ttl": "1h"}


def _on_the_marking_wire(llm_stub: LlmStub) -> dict[str, Any]:
    return {
        "llm_provider": "anthropic",
        "llm_kwargs": {"base_url": llm_stub.root_url, "model": "claude-sonnet-4-5"},
    }


def _marks(content: Any) -> list[Any]:
    """The mark of each block of ``content`` that carries one."""
    blocks = content if isinstance(content, list) else []
    return [block[_MARK] for block in blocks if _MARK in block]


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        pytest.param({}, [_DEFAULT_MARK], id="the default"),
        pytest.param({"system_content_kwargs": {_MARK: _CALLERS_MARK}}, [_CALLERS_MARK], id="the caller's"),
        pytest.param({"system_content_kwargs": {}}, [], id="none"),
    ],
)
async def test_the_system_prompt_carries_the_default_mark_the_caller_s_or_none(
    model_call_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    given: dict[str, Any],
    sent: list[Any],
) -> None:
    instructions = uniq("be brief")
    llm_stub.reset()
    llm_stub.script([{"content": "marked"}])

    await called(
        model_call_stack.api(),
        {
            "input": text_input(uniq("hello")),
            "instructions": {"content": instructions},
            **_on_the_marking_wire(llm_stub),
            **given,
        },
    )

    system = llm_stub.requests[-1]["system"]
    assert instructions in str(system)
    assert _marks(system) == sent


async def test_on_a_thread_the_newest_input_s_mark_is_sent_alone(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, first, second = uniq("thread"), uniq("first"), uniq("second")
    llm_stub.reset()
    llm_stub.script([{"content": "one"}, {"content": "two"}])
    marked = {"thread": thread, "user_content_kwargs": {_MARK: _DEFAULT_MARK}, **_on_the_marking_wire(llm_stub)}

    await called(api, {"input": text_input(first), **marked})
    await called(api, {"input": text_input(second), **marked})

    users = [message for message in llm_stub.requests[-1]["messages"] if message["role"] == "user"]
    assert [(_marks(message["content"])) for message in users] == [[], [_DEFAULT_MARK]]
    assert first in str(users[0]["content"])
    assert second in str(users[1]["content"])
