"""A chat model that answers from a script and keeps what it was sent."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr


def answer(
    content: str = "",
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    invalid_tool_calls: list[dict[str, Any]] | None = None,
    model_name: str | None = "scripted-1",
    usage: tuple[int, int] | None = (3, 2),
) -> AIMessage:
    """A model answer carrying ``usage`` as ``(input, output)`` tokens and ``model_name``, where given."""
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        invalid_tool_calls=invalid_tool_calls or [],
        response_metadata={"model_name": model_name} if model_name else {},
        usage_metadata=(
            {"input_tokens": usage[0], "output_tokens": usage[1], "total_tokens": usage[0] + usage[1]}
            if usage
            else None
        ),
    )


class ScriptedChatModel(BaseChatModel):
    """Answers each request with the next message of ``script``; records each request and each bind."""

    script: list[AIMessage]
    _sent: list[list[BaseMessage]] = PrivateAttr(default_factory=list)
    _binds: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    @property
    def sent(self) -> list[list[BaseMessage]]:
        """The messages of each request, in order."""
        return self._sent

    @property
    def binds(self) -> list[dict[str, Any]]:
        """The tool names and keywords of each ``bind_tools`` call, in order."""
        return self._binds

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:  # type: ignore[override]
        names = [tool["name"] if isinstance(tool, dict) else tool.name for tool in tools]
        self._binds.append({"tools": names, **kwargs})
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        if len(self._sent) >= len(self.script):
            raise AssertionError(f"the script holds {len(self.script)} answers; request {len(self._sent) + 1} came")
        self._sent.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self.script[len(self._sent) - 1])])


class StreamingScriptedChatModel(ScriptedChatModel):
    """A :class:`ScriptedChatModel` that streams each answer: its text word by word, then its calls and figures."""

    def _stream(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> Iterator[ChatGenerationChunk]:
        message = self._generate(messages, stop, run_manager, **kwargs).generations[0].message
        assert isinstance(message, AIMessage)
        words = str(message.content).split(" ") if message.content else []
        for index, word in enumerate(words):
            yield ChatGenerationChunk(message=AIMessageChunk(content=word if index == 0 else f" {word}"))
        calls = [
            tool_call_chunk(name=call["name"], args=json.dumps(call["args"]), id=call["id"], index=index)
            for index, call in enumerate(message.tool_calls)
        ]
        calls += [
            tool_call_chunk(name=call["name"], args=call["args"], id=call["id"], index=index)
            for index, call in enumerate(message.invalid_tool_calls, len(calls))
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=calls,
                response_metadata=message.response_metadata,
                usage_metadata=message.usage_metadata,
            )
        )
