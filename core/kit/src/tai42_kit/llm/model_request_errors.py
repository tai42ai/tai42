"""The failures of a run's model requests, as the model's provider raised them.

On a run's config the handler sees every model request made under the run and keeps each error one raised, so the
run's caller tells a provider's refusal apart from any other failure by the object it raised, never by its type.
"""

from __future__ import annotations

from typing import Any

from langchain_core.callbacks import AsyncCallbackHandler


class ModelRequestErrorsHandler(AsyncCallbackHandler):
    """Keeps every error a model request under the run raised."""

    def __init__(self) -> None:
        """Start with no error kept."""
        super().__init__()
        self._errors: list[BaseException] = []

    async def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        """Keep ``error``, raised by a model request."""
        self._errors.append(error)

    def raised_by_model_request(self, exc: BaseException) -> bool:
        """Whether ``exc``, or an exception it was raised from, is an error a model request of the run raised."""
        seen: set[int] = set()
        current: BaseException | None = exc
        while current is not None and id(current) not in seen:
            if any(current is error for error in self._errors):
                return True
            seen.add(id(current))
            current = current.__cause__ or current.__context__
        return False


__all__ = ["ModelRequestErrorsHandler"]
