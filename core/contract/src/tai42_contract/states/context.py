"""The ambient state-context carrier for downstream state writes.

The one contextvar every door deposits a :class:`~tai42_contract.states.StateContext` on, so downstream state writes
resolve their subject and complete their write provenance without a per-door argument.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from tai42_contract.states.models import StateContext

__all__ = ["current_state_context", "state_context"]

_current_state_context: ContextVar[StateContext | None] = ContextVar("tai42_states_context", default=None)


@contextmanager
def state_context(ctx: StateContext) -> Generator[None]:
    """Deposit ``ctx`` as the ambient state context for the duration of the block.

    A door wraps the work it drives so every downstream write completes its
    provenance from it, and the token is reset in the ``finally`` so it never
    leaks past the door.
    """
    token = _current_state_context.set(ctx)
    try:
        yield
    finally:
        _current_state_context.reset(token)


def current_state_context() -> StateContext | None:
    """Return the ambient :class:`StateContext` the current door deposited, or ``None`` outside a door."""
    return _current_state_context.get()
