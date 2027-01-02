"""A model call's usage: read from its LangChain result, and reported to the dispatch it runs in.

:func:`model_call_usage` reads the token counts a provider reported on a result.
:class:`DispatchUsageCallbackHandler` reports each answered model call's usage through the
contract's dispatch-usage seam, so the dispatch the call runs inside records it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, override
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from tai42_contract.monitoring import TokenUsage
from tai42_contract.tools import report_dispatch_usage

from tai42_kit.llm.request_end import response_ended_in_error

__all__ = ["DispatchUsageCallbackHandler", "generated_message", "model_call_usage"]


def generated_message(response: LLMResult) -> BaseMessage | None:
    """The first generated chat message of ``response``, or ``None`` for a completion model's text."""
    generations = response.generations[0] if response.generations else []
    return generations[0].message if generations and isinstance(generations[0], ChatGeneration) else None


def model_call_usage(response: LLMResult) -> TokenUsage | None:
    """The token counts ``response`` reports — its message's ``usage_metadata``, else ``llm_output['token_usage']``.

    ``None`` when the provider reported neither.
    """
    message = generated_message(response)
    usage_metadata = getattr(message, "usage_metadata", None) if message is not None else None
    if usage_metadata:
        return TokenUsage(
            input_tokens=usage_metadata.get("input_tokens"),
            output_tokens=usage_metadata.get("output_tokens"),
            total_tokens=usage_metadata.get("total_tokens"),
        )
    token_usage = (response.llm_output or {}).get("token_usage")
    if isinstance(token_usage, Mapping) and token_usage:
        return TokenUsage(
            input_tokens=token_usage.get("input_tokens", token_usage.get("prompt_tokens")),
            output_tokens=token_usage.get("output_tokens", token_usage.get("completion_tokens")),
            total_tokens=token_usage.get("total_tokens"),
        )
    return None


class DispatchUsageCallbackHandler(BaseCallbackHandler):
    """Reports each answered model call's usage, an answer ended in an error among them, to the dispatch around it."""

    run_inline = True

    @override
    def on_llm_end(
        self, response: LLMResult, *, run_id: UUID, parent_run_id: UUID | None = None, **kwargs: Any
    ) -> None:
        """Report ``response``'s usage when the provider gave one."""
        usage = model_call_usage(response)
        if usage is not None:
            report_dispatch_usage(usage)

    @override
    def on_llm_error(
        self, error: BaseException, *, run_id: UUID, parent_run_id: UUID | None = None, **kwargs: Any
    ) -> None:
        """Report the usage of a call the provider answered and ended in an error."""
        if (response := response_ended_in_error(error)) is not None:
            self.on_llm_end(response, run_id=run_id, parent_run_id=parent_run_id)
