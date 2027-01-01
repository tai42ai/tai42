"""The middleware that shapes the messages of an outgoing request, at the model call alone."""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, override

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import AnyMessage


class OutgoingMessagesMiddleware(AgentMiddleware, ABC):
    """Sends a request with its messages as :meth:`outgoing` gives them; the thread keeps its own."""

    @abstractmethod
    def outgoing(self, messages: list[AnyMessage]) -> list[AnyMessage] | None:
        """The messages to send in place of ``messages``, or ``None`` to send them unchanged."""

    def _shaped(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        messages = self.outgoing(request.messages)
        return request if messages is None else request.override(messages=messages)

    @override
    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelCallResult[Any]:
        """Shape ``request.messages`` before the synchronous model call."""
        return handler(self._shaped(request))

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelCallResult[Any]:
        """Shape ``request.messages`` before the async model call."""
        return await handler(self._shaped(request))
