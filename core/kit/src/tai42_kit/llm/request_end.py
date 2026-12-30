"""How one request to a chat model ends where it ends with no answer.

A provider can answer a request and say that it ended the answer in an error: the request raises
:class:`AnswerEndedInErrorError`, whatever of the answer arrived. A model built with a ``total_timeout`` ends each
request that many seconds after its start, whatever arrives meanwhile and however often the provider's client tries
again, with :class:`RequestTotalTimeoutError`. Both are held at the model's generation hooks, the one point every
request of every caller passes.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import asynccontextmanager
from contextvars import copy_context
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.chat_models import generate_from_stream
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult, LLMResult
from pydantic import BaseModel, ValidationError

from tai42_kit.llm._vendor_class import with_hooks
from tai42_kit.llm.settings import TotalTimeout
from tai42_kit.model_refusals import _rule_text

__all__ = [
    "AnswerEndedInErrorError",
    "RequestTotalTimeoutError",
    "ending_reasons",
    "request_ending_class",
    "response_ended_in_error",
    "taken_total_timeout",
    "with_total_timeout",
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


class RequestTotalTimeoutError(TimeoutError):
    """A request was not finished within the model's ``total_timeout``."""

    def __init__(self, provider: str, seconds: int) -> None:
        """Name the provider, the setting and its value."""
        super().__init__(f"{provider} took longer than its total_timeout of {seconds} seconds for one request")


class _Settings(BaseModel):
    total_timeout: TotalTimeout | None = None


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


def taken_total_timeout(provider: str, settings: dict[str, Any]) -> int | None:
    """The ``total_timeout`` taken out of ``settings``; one that is no whole number of seconds raises ``ValueError``."""
    try:
        return _Settings(total_timeout=settings.pop("total_timeout", None)).total_timeout
    except ValidationError as exc:
        raise ValueError(f"{provider}: total_timeout: {_rule_text(exc.errors()[0])}") from None


def with_total_timeout[M: BaseChatModel](model: M, seconds: int | None) -> M:
    """``model``, of a :func:`request_ending_class`, with each request ended ``seconds`` after its start, if any."""
    # Past pydantic, which takes no name it does not declare; a copy of the model carries it.
    object.__setattr__(model, "_total_timeout", seconds)
    return model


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
    """The generation hooks of a vendor chat model, each request ended by its error ending and its total time.

    A vendor's hook may call another of them: the outer request's time then runs out first.
    """

    _provider: ClassVar[str]
    _total_timeout: int | None = None

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        generate = partial(super()._generate, messages, stop=stop, run_manager=run_manager, **kwargs)
        return self._answered(self._waited_for(generate, self._deadline(time.monotonic)))

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        async with self._until(self._deadline(asyncio.get_running_loop().time)):
            result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        return self._answered(result)

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        deadline = self._deadline(time.monotonic)
        pieces = super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
        chunks: list[ChatGenerationChunk] = []
        for chunk in iter(lambda: self._waited_for(partial(next, pieces, None), deadline), None):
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
        deadline = self._deadline(asyncio.get_running_loop().time)
        pieces = super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
        chunks: list[ChatGenerationChunk] = []
        async for chunk in pieces if deadline is None else self._timed(pieces, deadline):
            chunks.append(chunk)
            yield chunk
        self._stream_answered(chunks)

    def _deadline(self, clock: Callable[[], float]) -> float | None:
        """When, on ``clock``, a request that starts now is to end; ``None`` for one with no total time."""
        return None if self._total_timeout is None else clock() + self._total_timeout

    def _waited_for[T](self, call: Callable[[], T], deadline: float | None) -> T:
        """What ``call`` returns, waited for until ``deadline``; past it, :class:`RequestTotalTimeoutError`.

        A blocking call cannot be stopped from outside: one that is late goes on in a thread of its own until the
        provider ends it, and what it comes to is dropped.
        """
        if self._total_timeout is None or deadline is None:
            return call()
        ended: Future[T] = Future()

        def run() -> None:
            try:
                ended.set_result(call())
            except BaseException as exc:
                ended.set_exception(exc)

        threading.Thread(target=copy_context().run, args=(run,), name="model request", daemon=True).start()
        try:
            return ended.result(max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            if ended.done():
                raise
            raise RequestTotalTimeoutError(self._provider, self._total_timeout) from None

    @asynccontextmanager
    async def _until(self, deadline: float | None) -> AsyncIterator[None]:
        """End what runs inside at ``deadline``, raising :class:`RequestTotalTimeoutError`."""
        scope = asyncio.timeout_at(deadline)
        try:
            async with scope:
                yield
        except TimeoutError:
            if self._total_timeout is None or not scope.expired():
                raise
            raise RequestTotalTimeoutError(self._provider, self._total_timeout) from None

    async def _timed(
        self, pieces: AsyncIterator[ChatGenerationChunk], deadline: float
    ) -> AsyncIterator[ChatGenerationChunk]:
        """``pieces``, each waited for until ``deadline`` alone: a scope open over a yield would cancel the reader."""
        while True:
            async with self._until(deadline):
                piece = await anext(pieces, None)
            if piece is None:
                return
            yield piece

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
