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
from types import SimpleNamespace
from typing import Any

from tai42_contract.interactions import VisitOutcome
from tai42_contract.states import StateContext

from tai42_kit.utils.state_context import current_state_context, state_context

_bound: ContextVar[str | None] = ContextVar("fake_job_bound_identity", default=None)


def bound_identity() -> str | None:
    """The identity the innermost fake bind holds, ``None`` outside every bind."""
    return _bound.get()


class FakeIdentityBindError(PermissionError):
    """The fake builder's refusal, carrying the one text."""


class FakeMissingJobIdentityError(RuntimeError):
    """The fake frame's internal error for a task's or a callback's job carrying no identity."""


class FakeJobInteractions:
    def __init__(self, *, gate_on: bool = False) -> None:
        self.gate_on = gate_on
        self.unbindable: set[str] = set()
        self.binds: list[tuple[str, str | None, str | None]] = []
        self.visit_calls: list[SimpleNamespace] = []
        self.parked_contexts: list[Any] = []
        self.fire_identity: tuple[str, str] | None = None
        self.fire_owners: list[str] = []

    def current_fire_identity(self) -> tuple[str, str] | None:
        return self.fire_identity

    async def list_parked_for(self, context: Any) -> list[Any]:
        self.parked_contexts.append(context)
        return []

    async def visit(
        self,
        *,
        target_name: str,
        cancel: list[str],
        resume: list[Any],
        start: Any,
        extras: Any,
        state_binding: Any,
        receives_outcome: bool,
    ) -> VisitOutcome:
        result = await start(extras) if start is not None else None
        self.visit_calls.append(
            SimpleNamespace(
                target_name=target_name,
                cancel=list(cancel),
                resume=list(resume),
                started=start is not None,
                extras=dict(extras),
                state_binding=state_binding,
                receives_outcome=receives_outcome,
                context=current_state_context(),
            )
        )
        return VisitOutcome(
            action="started" if start is not None else "none",
            kind="result" if start is not None else "none",
            result=result,
        )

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
