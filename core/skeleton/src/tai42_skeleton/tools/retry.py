"""The tool-level retry seam: the declared-policy registry and the attempt loop the dispatch runs through.

THE SEAM
--------
Retry happens at the ``run_tool`` seam every tool call goes through, INSIDE the
runs-index record and the attribution stamp and AFTER the execution-identity
authorization and the tool resolution — so a retried call is ONE logical dispatch:
one run-index row (its terminal outcome is the FINAL result, each attempt's outcome
recorded on it), one authorization decision, one resolved target re-fired per attempt.
Every door shares the behavior — composed tools, hooks, backend workers, direct calls,
the MCP ``tools/call`` edge and the client-tool handle an in-process agent invokes,
whose tool failure reaches the agent as a ``ClientToolError`` only once the declared
policy's attempts are spent.

OPT-IN, ALLOWLIST, BOUNDED
--------------------------
No declared policy means ``dispatch_with_retry`` awaits the attempt once — no
span, no sleep — and records its one outcome. With a policy, only an error the classification door
admits is retried (:func:`_retry_delay`): an explicit boolean ``retryable``
verdict on the error wins in both directions (the ``ChannelDeliveryError``
shape), otherwise the error's :class:`~tai42_contract.errors.ErrorKind` must
sit in the policy's declared allowlist — an UNKNOWN/unclassified error is never
retried. Attempts are capped by the policy; the wait is the exponential backoff
widened to a server-provided ``retry_after`` when the error carries one (the
channel-delivery loop's precedent — the medium's ask wins, never narrows), that
honored ask itself ceilinged so a downstream's runaway Retry-After can't park a
detached dispatch across its whole attempt budget.
Cancellation and any other ``BaseException`` propagate immediately, unretried.

COMPOSITION WITH BODY-INTERNAL RETRY
------------------------------------
A body that loops attempts itself (the channel delivery seams) composes by
DECLARATION OWNERSHIP: undeclared, this seam adds zero outer attempts however
transient the terminal error is typed; declared, the outer attempts are the
author's explicit assertion on top of the internal budget (see the
``ToolRetryPolicy`` contract docs).

MONITORING
----------
Each attempt of a policy-armed dispatch is wrapped in a ``tool-attempt:<name>``
span stamping ``retry.attempt`` / ``retry.max_attempts`` — the ``send_span``
per-attempt idiom — emitted only when a trace is ambient (never a rootless
span). A failed attempt's span is ERROR-marked with the typed failure detail,
its ``retryable`` key this seam's decision (``true`` exactly when another attempt
follows); the spans carry no input/output (the run's existing seams already record the
payloads), only the retry mechanics.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.monitoring import MonitoringLevel, Span, SpanKind
from tai42_contract.tools import DEFAULT_RETRYABLE_KINDS, NEVER_RETRYABLE_KINDS, ToolRetryPolicy
from tai42_kit.utils.run_bound import run_bound

from tai42_skeleton.monitoring.span_metadata import _declared_retry_after, _explicit_retry_verdict, error_span_metadata
from tai42_skeleton.runs.recorded_values import error_text

logger = logging.getLogger(__name__)

# The loop's wait primitive, held as a module attribute so a test can capture
# the backoff schedule without wall-clock sleeps.
_sleep = asyncio.sleep

# A ceiling on how long a server-supplied ``retry_after`` may park one attempt.
# The medium's ask widens the wait, but a detached dispatch (a backend worker
# with no turn budget) running near ``max_attempts`` must not honor a
# downstream's hour-scale Retry-After repeatedly — that would strand the worker
# for the better part of a day on a single stuck call. Five minutes still
# honors a genuine "come back shortly" while bounding the pathological (or
# hostile) header; a caller with a tighter budget cancels sooner, and that
# cancellation propagates unretried. Only the server's ask is bounded here —
# the backoff's own ``cap_seconds`` is the author's explicit choice, untouched.
_MAX_RETRY_AFTER_SECONDS = 300.0


class ToolRetryRegistry:
    """The process-wide per-tool retry-policy registry.

    The body behind a base tool's ``retry`` declaration on ``@app.tools.tool``.
    Reset on every ``start()`` (like the tool-references registry) so a reload
    re-imports the tool modules and re-registers cleanly; a duplicate name within
    one load raises loudly (a silent overwrite could swap a tool's declared
    idempotency claim out from under it).
    """

    def __init__(self) -> None:
        """Create an empty registry."""
        self._policies: dict[str, ToolRetryPolicy] = {}

    def register(self, name: str, policy: ToolRetryPolicy) -> None:
        """Register ``policy`` for tool ``name``; a duplicate name raises loudly."""
        if name in self._policies:
            raise ValueError(f"retry policy for tool {name!r} is already registered")
        self._policies[name] = policy

    def get(self, name: str) -> ToolRetryPolicy | None:
        """The retry policy registered for ``name``, or ``None`` when none is."""
        return self._policies.get(name)

    def reset(self) -> None:
        """Clear every registered policy (called on each ``start()``)."""
        self._policies.clear()


def _kind_allowlist(policy: ToolRetryPolicy) -> frozenset[ErrorKind]:
    """The error kinds ``policy`` admits for kind-based retry.

    The contract's default transient set for ``retryable=True``, nothing for ``retryable=False``,
    the declared tuple otherwise (the model already rejected the never-retryable
    kinds at declaration; subtracting them keeps the door honest regardless).
    """
    if policy.retryable is True:
        return DEFAULT_RETRYABLE_KINDS
    if policy.retryable is False:
        return frozenset()
    return frozenset(policy.retryable) - NEVER_RETRYABLE_KINDS


def _retry_delay(exc: Exception, policy: ToolRetryPolicy, attempt: int) -> float | None:
    """Seconds to wait before re-firing a failed attempt, or ``None`` when it must not be retried.

    Not retried on a non-idempotent policy (the double-send belt behind the
    model's structural guard), a spent attempt budget, a run whose time is spent
    (another attempt would have no clock left to end it), or an error the
    classification door refuses — an explicit ``retryable=False`` verdict, or no
    verdict and a kind outside the policy's allowlist. The wait is the capped
    exponential backoff, widened to the error's ``retry_after`` when the server
    asked for longer (widen-only: a shorter ask never narrows the backoff), the
    honored ``retry_after`` itself bounded by :data:`_MAX_RETRY_AFTER_SECONDS` so
    a downstream's runaway ask can't park a detached dispatch.
    """
    if not policy.idempotent:
        return None
    if attempt >= policy.max_attempts:
        return None
    bound = run_bound()
    if bound is not None and bound.timed_out():
        return None
    verdict = _explicit_retry_verdict(exc)
    if verdict is False:
        return None
    if verdict is None and error_kind(exc) not in _kind_allowlist(policy):
        return None
    backoff = policy.backoff
    delay = min(backoff.cap_seconds, backoff.initial_seconds * backoff.multiplier ** (attempt - 1))
    retry_after = _declared_retry_after(exc)
    if retry_after is None:
        return delay
    return max(delay, min(retry_after, _MAX_RETRY_AFTER_SECONDS))


class _AttemptSpan:
    """The handle of one attempt's span; a no-op outside a trace."""

    def __init__(self, span: Span | None) -> None:
        self._span = span

    def fail(self, exc: Exception, *, retryable: bool) -> None:
        """Mark the attempt ERROR with the failure detail and this seam's ``retryable`` decision."""
        if self._span is None:
            return
        self._span.update(
            level=MonitoringLevel.ERROR,
            status_message=error_text(exc),
            metadata=error_span_metadata(exc, retryable=retryable),
        )


@contextlib.contextmanager
def _attempt_span(tool_name: str, attempt: int, max_attempts: int) -> Iterator[_AttemptSpan]:
    """Wrap ONE attempt of a policy-armed dispatch in a ``tool-attempt:<name>`` span.

    Yields a no-op handle when no trace is ambient (a rootless attempt span would
    attach to no run — the ``send_span`` conditional-emit idiom). The caller marks a
    failure through the handle once it has decided whether another attempt follows.
    """
    from tai42_skeleton.monitoring import get_monitoring

    writer = get_monitoring().writer
    if writer.current_trace_id() is None:
        yield _AttemptSpan(None)
        return
    with writer.start_span(
        name=f"tool-attempt:{tool_name}",
        kind=SpanKind.TOOL,
        metadata={"retry.attempt": attempt, "retry.max_attempts": max_attempts},
    ) as span:
        yield _AttemptSpan(span)


def _attempt_outcome(attempt: int, exc: Exception | None, *, retried: bool = False) -> dict[str, Any]:
    """One attempt's outcome as a run records it: its number, ``success`` or ``error`` with the error's kind."""
    if exc is None:
        return {"attempt": attempt, "outcome": "success"}
    return {"attempt": attempt, "outcome": "error", "error_kind": str(error_kind(exc)), "retried": retried}


async def dispatch_with_retry(
    tool_name: str,
    policy: ToolRetryPolicy | None,
    attempt_fn: Callable[[], Awaitable[Any]],
    *,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Run one logical tool dispatch under ``policy``.

    Fires ``attempt_fn`` up to ``max_attempts`` times, sleeping the classified backoff between
    attempts and propagating the LAST error (honest — never an earlier one replayed) when the
    budget is spent or the failure is not admitted for retry. ``on_attempt`` receives each
    attempt's outcome as it ends, so a recovered call is on the run's record.

    With ``policy=None`` this is one attempt, no span, no sleep. Only an ``Exception`` enters the
    retry decision or the outcome record; ``asyncio.CancelledError`` and any other
    ``BaseException`` propagate immediately.
    """
    note = on_attempt if on_attempt is not None else _note_nothing
    if policy is None:
        try:
            result = await attempt_fn()
        except Exception as exc:
            note(_attempt_outcome(1, exc))
            raise
        note(_attempt_outcome(1, None))
        return result
    attempt = 0
    while True:
        attempt += 1
        with _attempt_span(tool_name, attempt, policy.max_attempts) as attempt_span:
            try:
                result = await attempt_fn()
            except Exception as exc:
                delay = _retry_delay(exc, policy, attempt)
                attempt_span.fail(exc, retryable=delay is not None)
                note(_attempt_outcome(attempt, exc, retried=delay is not None))
                if delay is None:
                    raise
                logger.warning(
                    "tool %r attempt %d/%d failed; retrying in %ss",
                    tool_name,
                    attempt,
                    policy.max_attempts,
                    delay,
                    exc_info=exc,
                )
            else:
                note(_attempt_outcome(attempt, None))
                return result
        await _sleep(delay)


def _note_nothing(_outcome: dict[str, Any]) -> None:
    """The outcome sink of a dispatch whose attempts no run records."""


__all__ = ["ToolRetryRegistry", "dispatch_with_retry"]
