"""The failures of a run's model requests, as the model's provider raised them.

On a run's config the handler sees every model request made under the run and keeps each error one raised, so the
run's caller tells a provider's refusal apart from any other failure by the object it raised, never by its type.
"""

from __future__ import annotations

from typing import Any, override

from langchain_core.callbacks import AsyncCallbackHandler

from tai42_kit.utils.raised_chain import raised_chain


class ModelRequestErrorsHandler(AsyncCallbackHandler):
    """Keeps every error a model request under the run raised."""

    def __init__(self) -> None:
        """Start with no error kept."""
        super().__init__()
        self._errors: list[BaseException] = []

    @override
    async def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        """Keep ``error``, raised by a model request."""
        self._errors.append(error)

    def model_request_error(self, exc: BaseException) -> BaseException | None:
        """The error a model request of the run raised that ``exc`` is or was raised from; ``None`` where it is none."""
        return next((raised for raised in raised_chain(exc) if any(raised is error for error in self._errors)), None)


__all__ = ["ModelRequestErrorsHandler"]
