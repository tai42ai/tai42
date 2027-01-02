"""Switching model replay on, the files it leaves, and counting vendor fakes for its tests."""

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, override

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field

from tai42_kit.settings import reset_all_settings


def set_replay(monkeypatch, mode: str, directory: Path) -> None:
    monkeypatch.setenv("MODEL_REPLAY_MODE", mode)
    monkeypatch.setenv("MODEL_REPLAY_DIR", str(directory))
    reset_all_settings()


def files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*") if path.is_file())


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class CountingChatModel(BaseChatModel):
    """Answers ``answer <n>`` to its n-th live call and keeps every call it received."""

    model_name: str = "fake-chat"
    calls: list[dict[str, Any]] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)

    @property
    @override
    def _llm_type(self) -> str:
        return "counting"

    def _answer(self, hook: str, messages: list[BaseMessage], stop: list[str] | None, kwargs: dict) -> str:
        self.calls.append({"hook": hook, "messages": messages, "stop": stop, **kwargs})
        return f"answer {len(self.calls)}"

    def _result(self, text: str) -> ChatResult:
        message = AIMessage(
            content=text,
            id="vendor-id",
            tool_calls=self.tool_calls,
            response_metadata={"finish": "stop"},
            usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        )
        return ChatResult(
            generations=[ChatGeneration(message=message, generation_info={"logprobs": None})],
            llm_output={"model_name": "fake-chat-dated"},
        )

    def _chunks(self, text: str) -> Iterator[ChatGenerationChunk]:
        word, number = text.split(" ")
        yield ChatGenerationChunk(message=AIMessageChunk(content=word, id="vendor-id"))
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=f" {number}",
                id="vendor-id",
                usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            ),
            generation_info={"finish": "stop", "model_name": "fake-chat-dated"},
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        return self._result(self._answer("_generate", messages, stop, kwargs))

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        return self._result(self._answer("_agenerate", messages, stop, kwargs))

    def _stream(self, messages, stop=None, run_manager=None, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        yield from self._chunks(self._answer("_stream", messages, stop, kwargs))

    async def _astream(
        self, messages, stop=None, run_manager=None, **kwargs: Any
    ) -> AsyncIterator[ChatGenerationChunk]:
        for chunk in self._chunks(self._answer("_astream", messages, stop, kwargs)):
            yield chunk

    @override
    def bind_tools(self, tools, *, tool_choice=None, **kwargs: Any):
        return self.bind(tools=tools, **kwargs)


class CountingEmbeddings(Embeddings):
    """Answers vectors carrying the number of live calls so far."""

    def __init__(self, model: str = "fake-embedding", **settings: Any) -> None:
        self.model = model
        for name, value in settings.items():
            setattr(self, name, value)
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []

    def _vector(self, hook: str, value: Any, kwargs: dict[str, Any]) -> list[float]:
        self.calls.append((hook, value, kwargs))
        return [float(len(self.calls)), 0.1]

    def embed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        vector = self._vector("embed_documents", texts, kwargs)
        return [vector for _ in texts]

    def embed_query(self, text: str, **kwargs: Any) -> list[float]:
        return self._vector("embed_query", text, kwargs)

    async def aembed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        vector = self._vector("aembed_documents", texts, kwargs)
        return [vector for _ in texts]

    async def aembed_query(self, text: str, **kwargs: Any) -> list[float]:
        return self._vector("aembed_query", text, kwargs)
