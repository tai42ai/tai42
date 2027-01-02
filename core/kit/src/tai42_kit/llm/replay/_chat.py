"""Chat models that answer from recordings.

LangChain brings every public call (invoke, stream, events, batch, their async forms and any binding)
to four hooks, which is where the recording sits. A recorded stream is replayed as one chunk carrying
the whole message, and a call being recorded is answered the same way: the live stream is read to its
end, recorded, and then answered from the recording.
"""

from collections.abc import AsyncIterator, Iterator
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, override

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, message_chunk_to_message
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.outputs.chat_generation import merge_chat_generation_chunks
from pydantic_core import to_jsonable_python

from tai42_kit.llm._vendor_class import with_hooks
from tai42_kit.llm.model_label import model_label
from tai42_kit.llm.replay._calls import ReplayCall, ReplayCalls, active_replay
from tai42_kit.llm.replay._errors import ModelReplayUnsupportedError
from tai42_kit.llm.replay._key import chat_projection

if TYPE_CHECKING:
    _ChatModel = BaseChatModel
else:
    # The vendor class supplies the base at runtime; a pydantic mixin would come before it in field order.
    _ChatModel = object


class _ChatCall:
    """One call of a chat model, answered from its recording or, where it has none, from what is recorded of it."""

    def __init__(self, call: ReplayCall) -> None:
        self._call = call

    @cached_property
    def replayed(self) -> ChatGeneration | None:
        """The recorded generation, marked so that monitoring tells it from a live one; a recorded overflow raises."""
        if self._call.recorded is None:
            return None
        generation = _generation(self._call.recorded)
        generation.message.response_metadata["model_replay"] = {"mode": "replay", "key": self._call.key}
        return generation

    def record(self, response: dict[str, Any]) -> ChatGeneration:
        """Record the live ``response``; the generation to answer with."""
        return _generation(self._call.record(response))

    def record_overflow(self, overflow: ContextOverflowError) -> ChatGeneration:
        """Record a refusal of the input as too long for the model, then raise it.

        Callers recover from it by sending less, so a replay has to meet it again. Any other failure is not
        an answer to the input and leaves no recording. An answer another process recorded first is returned.
        """
        recorded = self._call.record({"context_overflow": str(overflow)})
        if "context_overflow" in recorded:
            raise overflow
        return _generation(recorded)


class ReplayChatModelMixin(_ChatModel):
    """The generation hooks of a vendor chat model, answered from recordings."""

    _replay: ClassVar[ReplayCalls]

    # LangChain prefers a vendor's own event hook over ``_stream`` when it has one; without it every
    # event is built from the hooks below.
    _stream_chat_model_events: ClassVar[None] = None
    _astream_chat_model_events: ClassVar[None] = None

    @override
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        call = self._open(messages, stop, kwargs)
        if call.replayed is not None:
            return _result(call.replayed)
        try:
            live = super()._generate(messages, stop=stop, **kwargs)
        except ContextOverflowError as exc:
            return _result(call.record_overflow(exc))
        return _result(call.record(_response_of_result(live, model_label(self))))

    @override
    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        call = self._open(messages, stop, kwargs)
        if call.replayed is not None:
            return _result(call.replayed)
        try:
            live = await super()._agenerate(messages, stop=stop, **kwargs)
        except ContextOverflowError as exc:
            return _result(call.record_overflow(exc))
        return _result(call.record(_response_of_result(live, model_label(self))))

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        call = self._open(messages, stop, kwargs)
        if call.replayed is not None:
            chunk = _chunk(call.replayed)
        else:
            try:
                live = merge_chat_generation_chunks(list(super()._stream(messages, stop=stop, **kwargs)))
            except ContextOverflowError as exc:
                chunk = _chunk(call.record_overflow(exc))
            else:
                if live is None:
                    return
                chunk = _chunk(call.record(_response_of_stream(live)))
        if run_manager is not None:
            run_manager.on_llm_new_token(chunk.text, chunk=chunk)
        yield chunk

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        call = self._open(messages, stop, kwargs)
        if call.replayed is not None:
            chunk = _chunk(call.replayed)
        else:
            try:
                live = merge_chat_generation_chunks(
                    [chunk async for chunk in super()._astream(messages, stop=stop, **kwargs)]
                )
            except ContextOverflowError as exc:
                chunk = _chunk(call.record_overflow(exc))
            else:
                if live is None:
                    return
                chunk = _chunk(call.record(_response_of_stream(live)))
        if run_manager is not None:
            await run_manager.on_llm_new_token(chunk.text, chunk=chunk)
        yield chunk

    def _open(self, messages: list[BaseMessage], stop: list[str] | None, kwargs: dict[str, Any]) -> _ChatCall:
        return _ChatCall(self._replay.open(chat_projection(model_label(self), messages, stop, kwargs)))


def replay_chat_model_class[M: BaseChatModel](vendor: type[M]) -> type[M]:
    """The class to build ``vendor`` models from: ``vendor`` itself unless a replay mode is on."""
    replay = active_replay()
    return vendor if replay is None else with_hooks(vendor, ReplayChatModelMixin, _replay=replay)


def _response_of_result(result: ChatResult, model: str) -> dict[str, Any]:
    if len(result.generations) != 1:
        raise ModelReplayUnsupportedError(
            f"model {model!r} gave {len(result.generations)} answers to one call; a recording holds exactly one"
        )
    generation = result.generations[0]
    # LangChain shows a single answer's ``llm_output`` (the served model's name among it) in the message's
    # metadata; recorded there, it is on the replayed message too.
    metadata = {**(result.llm_output or {}), **generation.message.response_metadata}
    return _response(generation.message, metadata, generation.generation_info)


def _response_of_stream(merged: ChatGenerationChunk) -> dict[str, Any]:
    message = message_chunk_to_message(merged.message)
    return _response(message, message.response_metadata, merged.generation_info)


def _response(message: BaseMessage, metadata: dict[str, Any], info: dict[str, Any] | None) -> dict[str, Any]:
    stored = message.model_copy(update={"id": None, "response_metadata": metadata})
    return {"message": stored.model_dump(mode="json"), "generation_info": to_jsonable_python(info)}


def _generation(response: dict[str, Any]) -> ChatGeneration:
    """The generation a recording holds; a recorded overflow raises."""
    if "context_overflow" in response:
        raise ContextOverflowError(response["context_overflow"])
    message = AIMessage.model_validate(response["message"])
    return ChatGeneration(message=message, generation_info=response["generation_info"])


def _result(generation: ChatGeneration) -> ChatResult:
    return ChatResult(generations=[generation])


def _chunk(generation: ChatGeneration) -> ChatGenerationChunk:
    fields = generation.message.model_dump(exclude={"type"})
    return ChatGenerationChunk(
        message=AIMessageChunk(**fields, chunk_position="last"), generation_info=generation.generation_info
    )
