"""How a model call ends without an answer and without a pause: each end a typed refusal with its stream code.

Each refusal carries the ``code`` its stream's ``error`` frame names; an exception that maps to none ends the
stream with ``engine_error``.
"""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError

from tai42_skeleton.operations.errors import ConflictError, UpstreamError, ValidationRejectedError


class ModelCallEndError(OperationError):
    """A model call that ended without an answer and without a pause; ``code`` names it on the stream."""

    code: ClassVar[str] = "engine_error"


class StepBoundReachedError(ModelCallEndError, ValidationRejectedError):
    """The loop reached its step bound without an answer."""

    code: ClassVar[str] = "step_bound"

    def __init__(self, max_steps: int) -> None:
        """Name the call's step bound."""
        super().__init__(f"the model call reached its step bound ({max_steps}) without an answer")


class StructuredOutputSpentError(ModelCallEndError, ValidationRejectedError):
    """The structured rail's re-prompts are spent; its text names the attempts."""

    code: ClassVar[str] = "structured_output_missing"


class ProviderRefusalError(ModelCallEndError, UpstreamError):
    """The model's provider refused a request."""

    code: ClassVar[str] = "provider_error"

    def __init__(self, text: str) -> None:
        """Carry the provider's own text."""
        super().__init__(f"the model refused the request: {text}")


class UsageMissingError(ModelCallEndError, UpstreamError):
    """A model response carried no usage figures."""

    code: ClassVar[str] = "usage_missing"


class BudgetSpentError(ModelCallEndError):
    """A synchronous call past its turn budget, in the budget's own words."""

    status: ClassVar[int] = 504
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.TIMED_OUT
    code: ClassVar[str] = "timeout"


class ThreadStillResumedError(ModelCallEndError, ConflictError):
    """A paused run of the thread is still being resumed past the platform's redelivery horizon."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str, seconds: int) -> None:
        """Name the thread as the caller gave it and the horizon waited."""
        super().__init__(f"thread {thread} is still being resumed after {seconds} seconds")


class UnsupportedToolResultError(ModelCallEndError, ValidationRejectedError):
    """A tool answered audio, which the model call does not pass to the model."""

    code: ClassVar[str] = "unsupported_tool_result"


class CallerAskRefusedError(ModelCallEndError, ValidationRejectedError):
    """A caller ask the declaration in force says cannot land, in the park seam's words."""

    code: ClassVar[str] = "engine_error"


__all__ = [
    "BudgetSpentError",
    "CallerAskRefusedError",
    "ModelCallEndError",
    "ProviderRefusalError",
    "StepBoundReachedError",
    "StructuredOutputSpentError",
    "ThreadStillResumedError",
    "UnsupportedToolResultError",
    "UsageMissingError",
]
