"""Whether an MCP call's result exposed a secret: noted where the result reveals it, read where it is recorded."""

from __future__ import annotations

from contextvars import ContextVar

# Read by the preset output stage to redact its failure text and by the run records to hold the placeholder, so a
# revealed secret never rides a logged validation error or a record. Each MCP request runs in its own task/context,
# so the default is fresh per call — no cross-call reset is needed.
revealed_secret_presence: ContextVar[bool] = ContextVar("revealed_secret_presence", default=False)


def note_secret_reveal() -> None:
    """Record that this task's MCP result exposed a secret."""
    revealed_secret_presence.set(True)


def secret_was_revealed() -> bool:
    """Whether this task's MCP result exposed a secret."""
    return revealed_secret_presence.get()
