"""The loop every tool call's attempts run in: one attempt, and once more where the call's retry level admits it.

It runs at the ``run_tool`` seam, inside the runs-index record and the attribution stamp and after the
execution-identity authorization and the tool's resolution; each attempt resolves the tool's connection itself. A
call made again is one logical dispatch, one run-index row whose terminal outcome is the final result, each attempt's
outcome recorded on it.

A failure is a raised ``Exception`` or a returned failed call's result. What is known of the failed attempt is what
the owner of the fact noted (:func:`~tai42_contract.retry.note_failure_state`); where nobody noted one, a returned
failure ran, and a raise is read by :func:`~tai42_contract.retry.raised_state`.

The second attempt starts at once and its outcome is final. Whatever the level, none is made after an attempt that
waited for a person's answer, however the question ended, after a failure that is no failure of the tool to pass (a
cancelled call, an act that landed with its completion owed, a run taken down), after one whose owner noted that a
second attempt would gain nothing (:func:`~tai42_contract.retry.note_retry_in_vain`), once a caller above the call
was stopped, or once the run's time is spent. A cancellation and any other ``BaseException`` propagate at once.

A call made once opens no span. The second attempt is one ``tool-attempt:<name>`` span where a trace is ambient, with
what was known of the first failure; its own failure marks it ERROR. It carries no input or output.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.interactions.continuation import ParkRunTakenDownError
from tai42_contract.monitoring import MonitoringLevel, Span, SpanKind
from tai42_contract.retry import (
    FailureState,
    RetryLevel,
    caller_stopped,
    failure_state,
    failure_state_scope,
    raised_state,
    retry_in_vain,
)
from tai42_contract.tools import person_wait_scope
from tai42_kit.utils.error_text import error_text
from tai42_kit.utils.run_bound import run_bound

from tai42_skeleton.interactions.declined_submit import declined_submit_text
from tai42_skeleton.monitoring.span_metadata import error_span_metadata, failed_result_span_metadata
from tai42_skeleton.tools.failed_result import ResultFailure, result_failure

logger = logging.getLogger(__name__)

# The kinds no level makes a call again after.
_FINAL_KINDS: Final = frozenset({ErrorKind.CANCELLED, ErrorKind.COMPLETION_OWED})


@dataclass(frozen=True, slots=True)
class _FailedAttempt:
    """One failed attempt: its failure, its kind, and what was noted of it."""

    failure: Exception | ResultFailure
    kind: ErrorKind
    state: FailureState
    person_waited: bool
    in_vain: bool


def _is_made_again(retry: RetryLevel, failed: _FailedAttempt) -> bool:
    """Whether a call at ``retry`` is made once more after its first attempt failed as ``failed``."""
    if not retry.admits(failed.state) or failed.kind in _FINAL_KINDS:
        return False
    if failed.person_waited or failed.in_vain:
        return False
    if isinstance(failed.failure, ParkRunTakenDownError) or caller_stopped():
        return False
    bound = run_bound()
    return bound is None or not bound.timed_out()


async def _attempted(attempt_fn: Callable[[], Awaitable[Any]]) -> tuple[Any, _FailedAttempt | None]:
    """One attempt: what it returned, and its failure where it raised or returned one."""
    with failure_state_scope(), person_wait_scope() as wait:
        try:
            returned = await attempt_fn()
        except Exception as exc:
            state = failure_state() or raised_state(exc)
            return None, _FailedAttempt(exc, error_kind(exc), state, wait.waited, retry_in_vain())
        failure = result_failure(returned)
        if failure is None:
            return returned, None
        state = failure_state() or FailureState.RAN
        return returned, _FailedAttempt(failure, failure.kind, state, wait.waited, retry_in_vain())


async def _attempted_again(
    tool_name: str, first: _FailedAttempt, attempt_fn: Callable[[], Awaitable[Any]]
) -> tuple[Any, _FailedAttempt | None]:
    """The second attempt, in a ``tool-attempt:<name>`` span where a trace is ambient."""
    from tai42_skeleton.monitoring import get_monitoring

    writer = get_monitoring().writer
    if writer.current_trace_id() is None:
        return await _attempted(attempt_fn)
    with writer.start_span(
        name=f"tool-attempt:{tool_name}",
        kind=SpanKind.TOOL,
        metadata={"retry.attempt": 2, "error_kind": first.kind.value, "state": first.state.value},
    ) as span:
        returned, failed = await _attempted(attempt_fn)
        if failed is not None:
            _mark_failed(span, failed.failure)
        return returned, failed


def _mark_failed(span: Span, failure: Exception | ResultFailure) -> None:
    """Mark the second attempt's ``span`` ERROR with its own failure's detail."""
    if isinstance(failure, ResultFailure):
        text, metadata = failure.text, failed_result_span_metadata(failure.kind)
    else:
        text, metadata = error_text(failure), error_span_metadata(failure, retryable=False)
    span.update(level=MonitoringLevel.ERROR, status_message=text, metadata=metadata)


def _outcome(attempt: int, failed: _FailedAttempt | None, *, retried: bool = False) -> dict[str, Any]:
    """An attempt's outcome as a run records it."""
    if failed is None:
        return {"attempt": attempt, "outcome": "success"}
    return {
        "attempt": attempt,
        "outcome": "error",
        "error_kind": failed.kind.value,
        "state": failed.state.value,
        "retried": retried,
    }


async def dispatch_with_retry(
    tool_name: str,
    retry: RetryLevel,
    attempt_fn: Callable[[], Awaitable[Any]],
    *,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Run one logical tool dispatch at ``retry``: ``attempt_fn`` once, and once more where the level admits it.

    The last attempt's outcome is the call's, raised or returned. ``on_attempt`` receives each attempt's outcome as
    it ends, so a recovered call is on the run's record.
    """
    note = on_attempt if on_attempt is not None else _note_nothing
    returned, failed = await _attempted(attempt_fn)
    again = failed is not None and _is_made_again(retry, failed)
    note(_outcome(1, failed, retried=again))
    if failed is not None and again:
        raised = failed.failure if isinstance(failed.failure, Exception) else None
        declined = None if raised is None else declined_submit_text(raised)
        if declined is None:
            logger.warning(
                "tool %r failed (%s, %s); made once more", tool_name, failed.kind, failed.state, exc_info=raised
            )
        else:
            logger.warning(
                "tool %r failed (%s, %s); made once more: %s", tool_name, failed.kind, failed.state, declined
            )
        returned, failed = await _attempted_again(tool_name, failed, attempt_fn)
        note(_outcome(2, failed))
    if failed is not None and isinstance(failed.failure, Exception):
        raise failed.failure
    return returned


def _note_nothing(_outcome: dict[str, Any]) -> None:
    """The outcome sink of a dispatch whose attempts no run records."""


__all__ = ["dispatch_with_retry"]
