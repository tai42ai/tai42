"""A chat model that answers from a script and keeps what each request sent it."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from typing import Any, override

from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from pydantic import PrivateAttr


def answer(
    content: str = "", *, tool_calls: list[dict[str, Any]] | None = None, usage: tuple[int, int] | None = (3, 2)
) -> AIMessage:
    """A model answer carrying ``usage`` as ``(input, output)`` tokens."""
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        response_metadata={"model_name": "scripted-1"},
        usage_metadata=(
            {"input_tokens": usage[0], "output_tokens": usage[1], "total_tokens": usage[0] + usage[1]}
            if usage
            else None
        ),
    )


def call(name: str, call_id: str = "c1", **args: Any) -> AIMessage:
    """A model answer that calls ``name`` with ``args``."""
    return answer(tool_calls=[{"id": call_id, "name": name, "args": args}])


class ScriptedChatModel(BaseChatModel):
    """Answers each request with the next item of ``script``: a message, or an exception it raises."""

    _script: list[AIMessage | BaseException | Callable[[list[BaseMessage]], AIMessage]] = PrivateAttr()
    _sent: list[list[BaseMessage]] = PrivateAttr(default_factory=list)

    def __init__(self, script: list[AIMessage | BaseException | Callable[[list[BaseMessage]], AIMessage]]) -> None:
        super().__init__()
        self._script = list(script)

    @property
    @override
    def _llm_type(self) -> str:
        return "scripted"

    @property
    def sent(self) -> list[list[BaseMessage]]:
        """The messages of each request, in order."""
        return self._sent

    @override
    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        if len(self._sent) >= len(self._script):
            raise AssertionError(f"the script holds {len(self._script)} answers; request {len(self._sent) + 1} came")
        self._sent.append(list(messages))
        step = self._script[len(self._sent) - 1]
        if isinstance(step, BaseException):
            raise step
        message = step(messages) if callable(step) else step
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _stream(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> Iterator[ChatGenerationChunk]:
        message = self._generate(messages, stop, run_manager, **kwargs).generations[0].message
        assert isinstance(message, AIMessage)
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                tool_call_chunks=[
                    {"name": c["name"], "args": json.dumps(c["args"]), "id": c["id"], "index": i}
                    for i, c in enumerate(message.tool_calls)
                ],
                response_metadata=message.response_metadata,
                usage_metadata=message.usage_metadata,
            )
        )
