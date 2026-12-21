"""The deferred state binding in force around a run: put there by its door or by the drive that resumes it.

Whoever stores the run to be gone on with later takes it from here, so the binding's updates apply once, at the run's
real end.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from tai42_contract.interactions.models.deferred_binding import DeferredBinding

__all__ = [
    "BindingInForce",
    "binding_in_force",
    "current_deferred_binding",
    "deferred_binding_scope",
    "take_deferred_binding",
]


@dataclass
class BindingInForce:
    """The binding one span puts in force, and whether a run stored inside the span ``taken`` it."""

    deferred: DeferredBinding | None
    taken: bool = False


_in_force: ContextVar[BindingInForce | None] = ContextVar("tai42_binding_in_force", default=None)


def binding_in_force() -> BindingInForce | None:
    """The innermost span's binding, untaken; ``None`` outside every span."""
    return _in_force.get()


def current_deferred_binding() -> DeferredBinding | None:
    """The binding in force, as its door or a resume's drive deposited it, or ``None`` under no binding."""
    in_force = _in_force.get()
    return None if in_force is None else in_force.deferred


def take_deferred_binding() -> DeferredBinding | None:
    """The binding in force, for a run to be stored with: its span notes that it was taken."""
    in_force = _in_force.get()
    if in_force is None:
        return None
    in_force.taken = True
    return in_force.deferred


@contextmanager
def deferred_binding_scope(deferred: DeferredBinding | None) -> Generator[BindingInForce]:
    """Put ``deferred`` in force for the span of a run; ``None`` withholds the one around a run that has none.

    A nested park takes it by :func:`take_deferred_binding`, which the yielded :class:`BindingInForce` shows
    also after the span; the token is reset on exit so the binding never leaks past the span.
    """
    in_force = BindingInForce(deferred)
    token = _in_force.set(in_force)
    try:
        yield in_force
    finally:
        _in_force.reset(token)
