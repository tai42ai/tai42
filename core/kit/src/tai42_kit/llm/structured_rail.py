"""The structured-output rail of a model loop: the kit's plan bound to the loop, its answers judged.

:func:`structured_output_rail` plans a ``response_format`` for the loop's model
(:func:`~tai42_kit.llm.structured.plan_structured_output`) and returns the rail: a
``wrap_model_call`` middleware, mounted innermost, whose :attr:`StructuredOutputRailMiddleware.strategy`
is the ``response_format`` the loop hands ``create_agent``. Under the native plan the strategy
binds the provider's own grammar; under the tool plan it binds the structured-output tools,
with the library's own retry off so the rail is the one judge.

The rail judges every answer that ends the loop: a structured answer is validated against the
authored schema (:func:`~tai42_kit.llm.runtime.validate_structured_output`) and stored as
validated; a structured answer that does not parse or does not validate, and a final answer
with none, is fed back to the model and re-asked, up to ``LLM_LOOP_STRUCTURED_OUTPUT_RETRIES``
re-prompts over the whole run. A structured answer that validates raises
:class:`CutOffStructuredAnswerError` where the provider says its length cut it off. An answer
that calls tools continues the loop unjudged. A failed attempt and its feedback stay inside the
model step and never reach the loop's messages nor its stream: the rail's model calls stream no
tokens, and a step's kept answer reaches the stream whole once the step ends.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pydantic
from langchain.agents.factory import STRUCTURED_OUTPUT_ERROR_TEMPLATE
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain.agents.structured_output import ProviderStrategy, StructuredOutputError, ToolStrategy
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.constants import TAG_NOSTREAM

from tai42_kit.llm.model_requests import cut_by_length
from tai42_kit.llm.models import native_structured_output_kwargs
from tai42_kit.llm.runtime import validate_structured_output
from tai42_kit.llm.settings import llm_loop_settings
from tai42_kit.llm.structured import StructuredOutputPlan, plan_structured_output
from tai42_kit.utils.data.json_schema_util import JsonSchemaValidationError

__all__ = [
    "CutOffStructuredAnswerError",
    "NativeStructuredOutputStrategy",
    "StructuredOutputMissingError",
    "StructuredOutputRailMiddleware",
    "StructuredOutputRetriesSpentError",
    "structured_output_rail",
]

_VALIDATION_ERRORS = (JsonSchemaValidationError, pydantic.ValidationError)


class CutOffStructuredAnswerError(Exception):
    """A structured answer was cut off by its length; what came of it matches the schema and is still no answer."""

    def __init__(self) -> None:
        """Say what cut it."""
        super().__init__("the model's structured answer was cut off by its length")


class StructuredOutputMissingError(Exception):
    """A final answer that carries no structured answer."""

    def __init__(self, tool_names: list[str]) -> None:
        """Say how the answer is to be given: through one of ``tool_names``, or as JSON text where there are none."""
        if tool_names:
            names = ", ".join(repr(name) for name in tool_names)
            how = f"call one of the tools {names} with arguments that match its schema"
        else:
            how = "answer with JSON that matches the response schema"
        super().__init__(f"no structured answer was returned: {how}")


class StructuredOutputRetriesSpentError(Exception):
    """The rail's re-prompts are spent and the model has still given no matching answer."""

    def __init__(self, attempts: int) -> None:
        """Name how many answers the model gave, the last of which still did not match."""
        self.attempts = attempts
        super().__init__(f"the model produced no output matching response_format after {attempts} attempts")


class NativeStructuredOutputStrategy(ProviderStrategy):
    """The library's provider strategy, binding the kit's native kwargs for the plan's provider.

    The library binds :meth:`to_model_kwargs` with the loop's tools and parses an answer with
    no tool call as JSON against the plan's provider schema.
    """

    def __init__(self, plan: StructuredOutputPlan) -> None:
        """Bind ``plan``, a native plan."""
        if plan.provider_schema is None:
            raise ValueError("a native structured-output strategy needs a native plan")
        super().__init__(plan.provider_schema)
        self._model_kwargs = native_structured_output_kwargs(plan.provider, plan.name, plan.provider_schema)

    def to_model_kwargs(self) -> dict[str, Any]:
        """The kwargs that force the provider's native structured output."""
        return self._model_kwargs


def _strategy(plan: StructuredOutputPlan) -> NativeStructuredOutputStrategy | ToolStrategy[Any]:
    if plan.mode == "native":
        return NativeStructuredOutputStrategy(plan)
    if plan.tool_schema is None:
        raise ValueError("a tool structured-output strategy needs the plan's tool schema")
    return ToolStrategy(plan.tool_schema, handle_errors=False)


def _last_answer(messages: list[BaseMessage]) -> AIMessage | None:
    return next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)


def _tokens_held(model: BaseChatModel) -> BaseChatModel:
    """``model`` tagged so its runs stream no tokens into the graph's ``messages`` stream.

    What the rail has not judged is then never a delta.
    """
    return model.model_copy(update={"tags": [*(model.tags or []), TAG_NOSTREAM]})


def _feedback(answer: AIMessage | None, failure: Exception) -> list[AnyMessage]:
    """The messages that put ``failure`` to the model after its ``answer``.

    Each tool call of the answer that has an id is answered with the failure's text; an answer
    with none is followed by the text as a user turn.
    """
    text = STRUCTURED_OUTPUT_ERROR_TEMPLATE.format(error=str(failure))
    if answer is None:
        return [HumanMessage(content=text)]
    calls = [(call["id"], call["name"]) for call in answer.tool_calls if call["id"]]
    calls += [(call["id"], call["name"] or "") for call in answer.invalid_tool_calls if call["id"]]
    replies: list[AnyMessage] = [ToolMessage(content=text, tool_call_id=call_id, name=name) for call_id, name in calls]
    return [answer, *replies] if replies else [answer, HumanMessage(content=text)]


class StructuredOutputRailMiddleware(AgentMiddleware):
    """Judge every answer that ends the loop against the plan, re-prompting up to ``retries`` times.

    One rail serves one run: its count of re-prompts runs over the whole run. Only the async
    loop is served.
    """

    def __init__(self, plan: StructuredOutputPlan, retries: int) -> None:
        """Bind ``plan`` and allow ``retries`` re-prompts over the run."""
        super().__init__()
        self._plan = plan
        self._retries = retries
        self._failures = 0
        self._held: tuple[BaseChatModel, BaseChatModel] | None = None
        self.strategy = _strategy(plan)

    @property
    def tool_names(self) -> list[str]:
        """The structured-output tools the rail binds: one per schema under the tool plan, none under the native."""
        if isinstance(self.strategy, ToolStrategy):
            return [spec.name for spec in self.strategy.schema_specs]
        return []

    def _held_model(self, model: BaseChatModel) -> BaseChatModel:
        """``model`` tagged to stream no tokens: one copy, reused while the steps carry that same model object.

        The steps then share the copy's client.
        """
        held = self._held
        if held is None or held[0] is not model:
            held = self._held = (model, _tokens_held(model))
        return held[1]

    def _judge(self, response: ModelResponse) -> tuple[AIMessage | None, Exception | None]:
        """``(answer, failure)`` for ``response``: no failure where it passes, its structured answer then validated.

        Raises :class:`CutOffStructuredAnswerError` where a structured answer validates and its length cut it off.
        """
        answer = _last_answer(response.result)
        if response.structured_response is None:
            if answer is not None and answer.tool_calls:
                return answer, None
            # The library parses every native answer that calls no tool, so none left there is a parsed null.
            if answer is None or self._plan.mode != "native":
                return answer, StructuredOutputMissingError(self.tool_names)
        try:
            response.structured_response = validate_structured_output(
                response.structured_response, self._plan.validation_schema
            )
        except _VALIDATION_ERRORS as failure:
            return answer, failure
        # The library completes a streamed answer that was cut, so what came of it can match the schema.
        if answer is not None and cut_by_length(answer):
            raise CutOffStructuredAnswerError
        return answer, None

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Run the model step, re-asking it in place until its answer passes or the re-prompts are spent.

        Raises :class:`StructuredOutputRetriesSpentError` from the last failure once a failure
        comes with no re-prompt left, and :class:`CutOffStructuredAnswerError` at once.
        """
        current = request.override(model=self._held_model(request.model))
        while True:
            try:
                response = await handler(current)
            except StructuredOutputError as caught:
                answer, failure = caught.ai_message, caught
            else:
                answer, failure = self._judge(response)
                if failure is None:
                    return response
            self._failures += 1
            if self._failures > self._retries:
                raise StructuredOutputRetriesSpentError(self._failures) from failure
            current = current.override(messages=[*current.messages, *_feedback(answer, failure)])


def structured_output_rail(
    llm: BaseChatModel, provider: str, response_format: Any, *, binds_tools: bool
) -> StructuredOutputRailMiddleware:
    """The rail for ``response_format`` on ``llm`` of ``provider``, in a loop that binds tools of its own or none.

    It re-prompts up to ``LLM_LOOP_STRUCTURED_OUTPUT_RETRIES`` times over the run.

    ``response_format`` is a JSON-Schema dict or a pydantic class. What the plan refuses raises
    as :func:`~tai42_kit.llm.structured.plan_structured_output` raises it.
    """
    plan = plan_structured_output(llm, provider, response_format, binds_tools=binds_tools)
    return StructuredOutputRailMiddleware(plan, llm_loop_settings().structured_output_retries)
