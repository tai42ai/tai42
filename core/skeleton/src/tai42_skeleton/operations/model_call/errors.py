"""How a model call ends without an answer and without a pause: each end a typed refusal with its stream code.

Each refusal carries the ``code`` its stream's ``error`` frame names; an exception that maps to none ends the
stream with ``engine_error``.
"""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError, UnavailableError

from tai42_skeleton.operations.errors import (
    ConflictError,
    NotSupportedError,
    UpstreamError,
    ValidationRejectedError,
)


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


class StructuredOutputCutOffError(ModelCallEndError, ValidationRejectedError):
    """The model's structured answer was cut off by its length."""

    code: ClassVar[str] = "structured_output_cut_off"


class ProviderRefusalError(ModelCallEndError, UpstreamError):
    """The model's provider refused a request."""

    code: ClassVar[str] = "provider_error"

    def __init__(self, text: str) -> None:
        """Carry the provider's own text."""
        super().__init__(f"the model refused the request: {text}")


class ToolCallCutOffError(ModelCallEndError, ValidationRejectedError):
    """The model's answer was cut off by its length while it called tools; its text names them."""

    code: ClassVar[str] = "tool_call_cut_off"


class UsageMissingError(ModelCallEndError, UpstreamError):
    """A model response carried no usage figures."""

    code: ClassVar[str] = "usage_missing"


class BudgetSpentError(ModelCallEndError):
    """A synchronous call past its turn budget, in the budget's own words."""

    status: ClassVar[int] = 504
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.TIMED_OUT
    code: ClassVar[str] = "timeout"


class ThreadBusyError(ModelCallEndError, ConflictError):
    """The thread is still busy past the platform's redelivery horizon."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str, seconds: int, state: str) -> None:
        """Name the thread as the caller gave it, the horizon waited and what keeps the thread busy."""
        super().__init__(f"thread {thread} is still busy after {seconds} seconds: {state}")


class OwnCallsThreadError(ModelCallEndError, ConflictError):
    """The thread is held by a call this one runs inside."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str) -> None:
        """Name the thread as the caller gave it."""
        super().__init__(
            f"thread {thread} is the thread of the call this one runs inside: give it another thread, or none"
        )


class OwnRunsPauseError(ModelCallEndError, ConflictError):
    """A call of this one's own run stands paused on the thread."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str) -> None:
        """Name the thread as the caller gave it."""
        super().__init__(f"thread {thread} holds a paused call of this run: give it another thread, or none")


class OwnCallsThreadDeleteError(ModelCallEndError, ConflictError):
    """The thread a delete names is held by a call the delete runs inside."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str) -> None:
        """Name the thread as the caller gave it."""
        super().__init__(
            f"thread {thread} is the thread of the call this delete runs inside: delete it once that call has ended"
        )


class ThreadDriveLostError(ModelCallEndError, UnavailableError):
    """A drive lost its hold on its thread while it ran."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str) -> None:
        """Name the thread as the caller gave it."""
        super().__init__(
            f"the model call lost its hold on thread {thread} while running (its lease expired or another worker took "
            "it); what it wrote stands in the thread"
        )


class ThreadDeleteLostError(ModelCallEndError, UnavailableError):
    """The delete of a thread's stored conversation lost its hold on the thread."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str) -> None:
        """Name the thread as the caller gave it."""
        super().__init__(
            f"the delete of thread {thread} lost its hold on it (its lease expired or another worker took it): "
            "delete it again"
        )


class ThreadNeedsRedisError(ModelCallEndError, NotSupportedError):
    """A thread on a deployment of more than one process with no Redis to keep its drives apart in."""

    code: ClassVar[str] = "engine_error"

    def __init__(self, thread: str) -> None:
        """Name the thread as the caller gave it."""
        super().__init__(
            f"thread {thread} needs the model call's Redis on a deployment with more than one worker: set "
            "TAI_MODEL_CALL_REDIS_URL or TAI_DEFAULT_REDIS_URL"
        )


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
    "OwnCallsThreadDeleteError",
    "OwnCallsThreadError",
    "OwnRunsPauseError",
    "ProviderRefusalError",
    "StepBoundReachedError",
    "StructuredOutputCutOffError",
    "StructuredOutputSpentError",
    "ThreadBusyError",
    "ThreadDeleteLostError",
    "ThreadDriveLostError",
    "ThreadNeedsRedisError",
    "ToolCallCutOffError",
    "UnsupportedToolResultError",
    "UsageMissingError",
]
