"""The usage sum of a model loop's run: every model response made under the run's config."""

from __future__ import annotations

from typing import Any, override

from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.messages.ai import UsageMetadata, add_usage
from langchain_core.outputs import LLMResult

from tai42_kit.llm.model_call_usage import generated_message
from tai42_kit.llm.request_end import response_ended_in_error

__all__ = ["RunUsageCallbackHandler", "UsageFiguresMissingError"]


class UsageFiguresMissingError(RuntimeError):
    """A model response under the run carried no usage figures the sum could count."""

    def __init__(self) -> None:
        """Carry the one text the loop's loud end on missing figures reads."""
        super().__init__("the model's response carried no usage figures")


class RunUsageCallbackHandler(UsageMetadataCallbackHandler):
    """The library's usage handler, keeping count of the responses its sum leaves out.

    On a run's config it sees every model response made under the run, a middleware's own
    among them. The library sums a response only where its message carries ``usage_metadata``
    and a ``model_name``; any other response is left out of the sum, and :meth:`total` raises
    for it.
    """

    def __init__(self) -> None:
        """Start with no response summed and none left out."""
        super().__init__()
        self._left_out = 0

    @override
    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        """Sum ``response``'s figures, or count it as left out where it carries none to sum."""
        super().on_llm_end(response, **kwargs)
        message = generated_message(response)
        summed = (
            isinstance(message, AIMessage)
            and bool(message.usage_metadata)
            and bool(message.response_metadata.get("model_name"))
        )
        if not summed:
            with self._lock:
                self._left_out += 1

    @override
    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        """Sum the figures of a response the provider ended in an error."""
        if (response := response_ended_in_error(error)) is not None:
            self.on_llm_end(response)

    def total(self) -> UsageMetadata:
        """The run's figures summed over every model it called.

        Raises :class:`UsageFiguresMissingError` where any response was left out of the sum.
        """
        with self._lock:
            if self._left_out:
                raise UsageFiguresMissingError()
            summed = UsageMetadata(input_tokens=0, output_tokens=0, total_tokens=0)
            for usage in self.usage_metadata.values():
                summed = add_usage(summed, usage)
            return summed
