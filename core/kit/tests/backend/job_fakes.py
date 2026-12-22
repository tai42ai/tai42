"""The interactions facade a worker job binds and drives through, engine-free.

:class:`FakeJobInteractions` models the facade's two job binds as the skeleton's builder answers
them: with access control off every bind is the ``deployment`` identity, whatever the job carries;
with it on a schedule's job carrying no key, or a key in :attr:`FakeJobInteractions.unbindable`, is
refused with the one text for the bind's door, and a task's or a callback's job carrying no identity
fails with :class:`FakeMissingJobIdentityError`, the body never entered. The identity a bind holds is readable
through :func:`bound_identity` while its body runs; the continuation frame deposits the job's carried
context under the ``continuation`` door. ``visit`` runs its start and records the call.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from tai42_contract.states import StateContext

from tai42_kit.backend.testing import RecordingFireInteractions
from tai42_kit.utils.state_context import state_context

_bound: ContextVar[str | None] = ContextVar("fake_job_bound_identity", default=None)


def bound_identity() -> str | None:
    """The identity the innermost fake bind holds, ``None`` outside every bind."""
    return _bound.get()


class FakeIdentityBindError(PermissionError):
    """The fake builder's refusal, carrying the one text."""


class FakeMissingJobIdentityError(RuntimeError):
    """The fake frame's internal error for a task's or a callback's job carrying no identity."""


class FakeJobInteractions(RecordingFireInteractions):
    def __init__(self, *, gate_on: bool = False) -> None:
        super().__init__()
        self.gate_on = gate_on
        self.unbindable: set[str] = set()

    @asynccontextmanager
    async def _bind(self, door: str, runs_as: str | None, fingerprint: str | None) -> AsyncIterator[None]:
        self.binds.append((door, runs_as, fingerprint))
        if not self.gate_on:
            identity = "deployment"
        elif runs_as is None:
            raise FakeIdentityBindError(f"the {door} door's identity cannot be bound: it names no key")
        elif runs_as in self.unbindable:
            raise FakeIdentityBindError(f"the {door} door's identity cannot be bound: the key is disabled")
        else:
            identity = runs_as
        token = _bound.set(identity)
        try:
            yield
        finally:
            _bound.reset(token)

    def bound_execution_identity_for_fire(self, runs_as: str | None, fingerprint: str | None, *, owner: str) -> Any:
        self.fire_owners.append(owner)
        return self._bind("schedule", runs_as, fingerprint)

    @asynccontextmanager
    async def continuation_job_frame(
        self, runs_as: str | None, fingerprint: str | None, context: StateContext | None
    ) -> AsyncIterator[None]:
        if self.gate_on and runs_as is None:
            raise FakeMissingJobIdentityError("a continuation door's job carries no identity with access control on")
        async with self._bind("continuation", runs_as, fingerprint):
            if context is None:
                yield
                return
            with state_context(context.model_copy(update={"door": "continuation"})):
                yield
