"""How one request to a chat model ends where it ends with no answer.

A provider can answer a request and say that it ended the answer in an error: the request raises
:class:`AnswerEndedInErrorError`, whatever of the answer arrived. It is held at the model's generation hooks, the one
point every request of every caller passes.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import TYPE_CHECKING, Any, ClassVar

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.chat_models import generate_from_stream
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult, LLMResult

from tai42_kit.llm._vendor_class import with_hooks

__all__ = [
    "AnswerEndedInErrorError",
    "ending_reasons",
    "request_ending_class",
    "response_ended_in_error",
]

if TYPE_CHECKING:
    _ChatModel = BaseChatModel
else:
    # The vendor class supplies the base at runtime; a pydantic mixin would come before it in field order.
    _ChatModel = object

#: The word an answer the provider ended in an error carries, the provider's own or the library's for it. The library
#: joins a word that a stream sends more than once to one text, ``errorerror``.
_ENDED_IN_ERROR = re.compile(r"(error)\1*")


class AnswerEndedInErrorError(Exception):
    """The provider ended the model's answer in an error; ``response`` is what it answered, its figures among it."""

    def __init__(self, provider: str, response: LLMResult) -> None:
        """Name the provider and keep its ``response``."""
        super().__init__(f"{provider} ended the model's answer in an error")
        self.response = response


def ending_reasons(told: Mapping[str, Any]) -> list[str]:
    """Each word ``told``, an answer's metadata, gives for its ending, wherever the provider's adapter keeps it."""
    incomplete = told.get("incomplete_details") or {}
    reasons = (
        told.get("finish_reason"),
        told.get("normalized_finish_reason"),
        told.get("done_reason"),
        incomplete.get("reason"),
    )
    return [reason for reason in reasons if reason is not None]


def response_ended_in_error(error: BaseException) -> LLMResult | None:
    """What the provider answered where ``error`` is a request it ended in an error, else ``None``."""
    return error.response if isinstance(error, AnswerEndedInErrorError) else None


def request_ending_class[M: BaseChatModel](provider: str, vendor: type[M]) -> type[M]:
    """The class to build ``provider``'s models from: ``vendor``, its requests ended as this module says."""
    return with_hooks(vendor, _RequestEndMixin, _provider=provider)


def _ended_in_error(generation: ChatGeneration) -> bool:
    return any(
        _ENDED_IN_ERROR.fullmatch(reason)
        for told in (generation.generation_info or {}, generation.message.response_metadata)
        for reason in ending_reasons(told)
    )


class _RequestEndMixin(_ChatModel):
    """The generation hooks of a vendor chat model, a request the provider ended in an error raised as one."""

    _provider: ClassVar[str]

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._answered(super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs))

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._answered(await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs))

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        pieces = super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
        chunks: list[ChatGenerationChunk] = []
        for chunk in pieces:
            chunks.append(chunk)
            yield chunk
        self._stream_answered(chunks)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        pieces = super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
        chunks: list[ChatGenerationChunk] = []
        async for chunk in pieces:
            chunks.append(chunk)
            yield chunk
        self._stream_answered(chunks)

    def _stream_answered(self, chunks: list[ChatGenerationChunk]) -> None:
        if any(_ended_in_error(chunk) for chunk in chunks):
            self._answered(generate_from_stream(iter(chunks)))

    def _answered(self, result: ChatResult) -> ChatResult:
        """``result``, raising :class:`AnswerEndedInErrorError` where the provider ended its answer in an error."""
        for generation in result.generations[:1]:
            answer = generation.message
            if _ended_in_error(generation):
                told = {**(result.llm_output or {}), **(generation.generation_info or {}), **answer.response_metadata}
                whole = ChatGeneration(message=answer.model_copy(update={"response_metadata": told}))
                raise AnswerEndedInErrorError(
                    self._provider, LLMResult(generations=[[whole]], llm_output=result.llm_output)
                )
        return result
