"""Errors the conversations feature raises that a component outside the platform core catches by type."""

from __future__ import annotations

from tai42_contract.errors import UnavailableError

__all__ = ["ReactionRateLimitedError", "ThreadQueueOverflowError"]


class ThreadQueueOverflowError(UnavailableError):
    """The per-thread FIFO is full — a loud, retriable 503 rather than an unbounded backlog."""


class ReactionRateLimitedError(UnavailableError):
    """A participant's message reaction is over the route's rate cap; nothing of it was recorded."""
