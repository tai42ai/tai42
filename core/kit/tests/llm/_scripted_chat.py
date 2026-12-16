"""A chat model that answers from a script and keeps what it was sent."""

from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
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
