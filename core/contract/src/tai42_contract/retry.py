"""The retry choice a record makes for the tool it names, what is known of a failed attempt, and the caller's stop.

Every record that names a tool carries one :data:`ToolRetry`. The host's dispatch seam makes a failed call once
more where the record's :class:`RetryLevel` admits the failed attempt's :class:`FailureState`. The owner of the
fact writes that state with :func:`note_failure_state` before its failure leaves it, and with
:func:`note_retry_in_vain` that no second attempt could do better, after which none is made at any level.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import Annotated, Final

from pydantic import Field

from tai42_contract.errors import ErrorKind, is_transport_error, own_error_kind


class FailureState(StrEnum):
    """What is known of a failed attempt: whether the tool ran."""

    NEVER_REACHED = "never_reached"
    NOT_KNOWN = "not_known"
    RAN = "ran"


class RetryLevel(StrEnum):
    """After which failures a tool call is made once more, each level admitting what the ones before it admit."""

    NEVER = "never"
    NEVER_REACHED = "never_reached"
    NOT_KNOWN = "not_known"
    RETURNED_FAILURE = "returned_failure"

    def admits(self, state: FailureState) -> bool:
        """Whether a call at this level is made once more after an attempt that failed in ``state``."""
        return state in _ADMITTED[self]


_ADMITTED: Final[dict[RetryLevel, frozenset[FailureState]]] = {
    RetryLevel.NEVER: frozenset(),
    RetryLevel.NEVER_REACHED: frozenset({FailureState.NEVER_REACHED}),
    RetryLevel.NOT_KNOWN: frozenset({FailureState.NEVER_REACHED, FailureState.NOT_KNOWN}),
    RetryLevel.RETURNED_FAILURE: frozenset(FailureState),
}

ToolRetry = Annotated[
    RetryLevel,
    Field(
        description=(
            "Whether the call is made once more after a failure, by what is known of the failed call: `never`; "
            "`never_reached`, only where the tool was never reached; `not_known`, also where it is not known whether "
            "the tool ran; `returned_failure`, also where the tool returned a failure. Each admits the ones before "
            "it. A tool made again may act twice."
        )
    ),
]
"""The one field every record that names a tool carries its choice in, defaulting to ``RetryLevel.NEVER_REACHED``."""


_UNANSWERED_KINDS: Final = frozenset({ErrorKind.TIMED_OUT, ErrorKind.UNAVAILABLE})

_failure_state: ContextVar[FailureState | None] = ContextVar("tai42_failure_state", default=None)
_retry_in_vain: ContextVar[bool] = ContextVar("tai42_retry_in_vain", default=False)
_caller_stops: ContextVar[tuple[Callable[[], bool], ...]] = ContextVar("tai42_caller_stops", default=())


@contextmanager
def failure_state_scope() -> Generator[None]:
    """One attempt: nothing is noted of it as it begins, and what is noted inside it ends with it."""
    state = _failure_state.set(None)
    in_vain = _retry_in_vain.set(False)
    try:
        yield
    finally:
        _retry_in_vain.reset(in_vain)
        _failure_state.reset(state)


def note_failure_state(state: FailureState) -> None:
    """Write what the owner of the fact knows of the attempt in flight, whose failure it is about to give.

    ``never_reached`` is noted only by what stands before the tool on the attempt's path, or by a tool about itself
    before it acts: a note made inside a tool's body is the body's about itself, never the outer call's. A shared
    function a body may call never notes it, since it cannot know whether its caller has acted.

    It is read in the context it is written in: a task or a thread the attempt started writes only its own copy.
    """
    _failure_state.set(state)


def failure_state() -> FailureState | None:
    """The state noted of the attempt in flight, ``None`` where nobody wrote one."""
    return _failure_state.get()


def note_retry_in_vain() -> None:
    """Write that a second attempt would gain nothing: what it needs was sought during this one and not obtained.

    The attempt's state stays what it is; the call is not made again at any level, and this attempt's failure is its
    outcome. It is read in the context it is written in, as the state is.
    """
    _retry_in_vain.set(True)


def retry_in_vain() -> bool:
    """Whether a second attempt was noted to gain nothing over the attempt in flight."""
    return _retry_in_vain.get()


def raised_state(exc: BaseException) -> FailureState:
    """What is known of an attempt that raised ``exc`` where nobody noted a state.

    A transport failure, or an error whose own kind says that nobody answered, leaves it not known whether the tool
    ran; every other raise is a tool that ran. A kind only the error's cause has is not read.
    """
    unanswered = is_transport_error(exc) or own_error_kind(exc) in _UNANSWERED_KINDS
    return FailureState.NOT_KNOWN if unanswered else FailureState.RAN


@contextmanager
def caller_stop(check: Callable[[], bool]) -> Generator[None]:
    """Every tool call dispatched inside is not made again once ``check`` answers true.

    A stop set around this one stays in force beside it.
    """
    token = _caller_stops.set((*_caller_stops.get(), check))
    try:
        yield
    finally:
        _caller_stops.reset(token)


def caller_stopped() -> bool:
    """Whether any caller this call is dispatched under was stopped."""
    return any(check() for check in _caller_stops.get())


__all__ = [
    "FailureState",
    "RetryLevel",
    "ToolRetry",
    "caller_stop",
    "caller_stopped",
    "failure_state",
    "failure_state_scope",
    "note_failure_state",
    "note_retry_in_vain",
    "raised_state",
    "retry_in_vain",
]
