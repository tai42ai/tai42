"""A model request a middleware is handed, and handlers that note the messages each call passes on."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models import FakeListChatModel
from langchain_core.messages import AIMessage, AnyMessage


def model_request(messages: list[AnyMessage]) -> ModelRequest:
    """A request carrying ``messages``; the model is never invoked by a middleware, so one with no answer stands in."""
    return ModelRequest(model=FakeListChatModel(responses=[]), messages=messages)


def capturing_handler(seen: list[list[AnyMessage]]) -> Callable[[ModelRequest], ModelResponse]:
    """A handler that appends each request's messages to ``seen`` and answers ``ok``."""

    def handler(request: ModelRequest) -> ModelResponse:
        seen.append(request.messages)
        return ModelResponse(result=[AIMessage(content="ok")])

    return handler


def async_capturing_handler(seen: list[list[AnyMessage]]) -> Callable[[ModelRequest], Awaitable[ModelResponse]]:
    """The async form of :func:`capturing_handler`."""

    async def handler(request: ModelRequest) -> ModelResponse:
        seen.append(request.messages)
        return ModelResponse(result=[AIMessage(content="ok")])

    return handler
