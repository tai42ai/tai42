"""Loud, named failures of a model call's pause and its resume.

A resume fault raises: the platform's continuation seam keeps its due record on a raise and redelivers until the
resume completes, where a quiet return would clear the record and strand the pause.
"""

from __future__ import annotations

from datetime import datetime


class PauseEntryNotFoundError(RuntimeError):
    """No pause entry exists for the question being resumed."""

    def __init__(self, interaction_id: str) -> None:
        """Name the question."""
        self.interaction_id = interaction_id
        super().__init__(f"no model call pause entry for interaction {interaction_id!r}")


class PauseBarrierNotFoundError(RuntimeError):
    """The step's barrier the answers converge on is gone while an entry still points at it."""

    def __init__(self, thread_key: str, step: str) -> None:
        """Name the thread's key and the step."""
        self.thread_key = thread_key
        self.step = step
        super().__init__(f"no model call pause barrier for thread {thread_key!r} step {step!r}")


class PausedStepUnheldError(RuntimeError):
    """The platform holds none of the members of a step it is to end: no record carries the step's end."""

    def __init__(self, thread_key: str, step: str) -> None:
        """Name the thread's key and the step."""
        self.thread_key = thread_key
        self.step = step
        super().__init__(f"the platform holds no member of model call step {step!r} of thread {thread_key!r}")


class PauseInterruptNotPendingError(RuntimeError):
    """The interrupt an answer targets is not pending on the paused thread."""

    def __init__(self, interaction_id: str, interrupt_id: str) -> None:
        """Name the question and the interrupt."""
        self.interaction_id = interaction_id
        self.interrupt_id = interrupt_id
        super().__init__(f"model call interrupt {interrupt_id!r} for interaction {interaction_id!r} is not pending")


class PausedCheckpointMissingError(RuntimeError):
    """The thread being resumed holds no stored checkpoint: there is no paused run to go on with."""

    def __init__(self, thread_key: str) -> None:
        """Name the thread's key."""
        self.thread_key = thread_key
        super().__init__(f"model call thread {thread_key!r} holds no stored checkpoint to resume")


class PauseMarkerError(RuntimeError):
    """A paused tool message could not be reconciled with the resume's answers."""


class PauseExpiryExceedsRetentionError(RuntimeError):
    """A question's deadline outlives the thread's store: the paused run could not be resumed at it."""

    def __init__(self, interaction_id: str, expiry_at: str | None, horizon: datetime) -> None:
        """Name the question, its deadline and the store's horizon."""
        self.interaction_id = interaction_id
        self.expiry_at = expiry_at
        self.horizon = horizon
        deadline = "no expiry deadline" if expiry_at is None else f"expiry_at {expiry_at!r}"
        super().__init__(
            f"parked interaction {interaction_id!r} has {deadline}, which exceeds the run's "
            f"retention horizon {horizon.isoformat()}: a backing store would be swept before the "
            "ask resolves"
        )


__all__ = [
    "PauseBarrierNotFoundError",
    "PauseEntryNotFoundError",
    "PauseExpiryExceedsRetentionError",
    "PauseInterruptNotPendingError",
    "PauseMarkerError",
    "PausedCheckpointMissingError",
    "PausedStepUnheldError",
]
