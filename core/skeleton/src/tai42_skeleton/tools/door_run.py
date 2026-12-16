"""The outermost run a door starts: the binding guard, the run's stage scope and the door's state binding.

The dispatch chokepoint enters :func:`door_run` once, around a door's outermost dispatch. Inside it
every dispatch is NESTED: the guard is armed, so a nested dispatch applies no binding of its own.
The door's binding applies ONCE, here: injections write the run input before the run, the merged
binding is deposited for the span so a park deep inside captures it, and the updates apply after a
clean terminal the door observed. The arguments a door owns are written over the run input after
the injections, so no binding sets them.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from tai42_contract.interactions import ResumeBuffered, SuspendedInteraction

from tai42_skeleton.tools.stage_frames import run_stage_scope
from tai42_skeleton.tools.state_binding import apply_binding_injections, apply_binding_updates, deferred_binding_scope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from tai42_contract.states import StateBinding

    from tai42_skeleton.app.server import TaiMCP


# Armed for the span of a door's run, so a NESTED dispatch (a tool the run itself dispatches) never
# applies a binding — the door's binding is applied ONCE, around the outermost run.
_binding_scope_armed: ContextVar[bool] = ContextVar("tai42_binding_scope_armed", default=False)


# The arguments the door owns on the next outermost run it starts; a run takes them for its span alone.
_door_arguments: ContextVar[Mapping[str, Any] | None] = ContextVar("tai42_door_arguments", default=None)


@contextmanager
def door_arguments(arguments: Mapping[str, Any]) -> Iterator[None]:
    """Have the outermost run started in the body take ``arguments`` over its input, after its binding's injections."""
    token = _door_arguments.set(arguments)
    try:
        yield
    finally:
        _door_arguments.reset(token)


def outermost_run() -> bool:
    """Whether no door run is open yet: a dispatch made now is the outermost run of its door."""
    return not _binding_scope_armed.get()


@contextmanager
def nested_in_open_run() -> Iterator[None]:
    """Run the body's dispatches as nested in a run its caller opened and records: none is outermost."""
    token = _binding_scope_armed.set(True)
    try:
        yield
    finally:
        _binding_scope_armed.reset(token)


class DoorRun:
    """The handle a door drives to record its run's terminal, which decides whether updates apply.

    Updates apply ONLY on a clean output. A park signal — a ``SuspendedInteraction`` or a
    ``ResumeBuffered`` (a resume that left sibling asks open) — is not one, so it applies no updates
    (its injections, which ran before the run, still stand). A raise inside the run unwinds before
    :meth:`observe`, so a failed run applies no updates either.
    """

    def __init__(self) -> None:
        """Start with no observed terminal."""
        self.result: object = None
        self.succeeded: bool = False

    def observe(self, result: object) -> None:
        """Record the run's terminal ``result``; a park signal is not a success."""
        self.result = result
        self.succeeded = not isinstance(result, (SuspendedInteraction, ResumeBuffered))

    def observe_park(self) -> None:
        """Record a park the door recognized by other means than its result's type — never a success."""
        self.succeeded = False


@asynccontextmanager
async def door_run(
    app: TaiMCP, binding: StateBinding | None, run_input: dict[str, Any], door_id: str
) -> AsyncIterator[DoorRun]:
    """Open the door's outermost run around the caller's drive, yielding its :class:`DoorRun`.

    Arms the binding guard and opens the run's own stage frame stack for the span. With a
    ``binding``: its injections write ``run_input`` in place before the drive, the binding (with the
    post-injection input and ``door_id``) is deposited for the span, and its updates apply over the
    observed result after a clean terminal — one drive, one apply. ``None`` applies nothing. The
    arguments the door owns (:func:`door_arguments`) are then written over ``run_input``, and no run
    the drive starts takes them again.
    """
    owned = _door_arguments.get()
    armed_token = _binding_scope_armed.set(True)
    owned_token = _door_arguments.set(None)
    try:
        with run_stage_scope():
            run = DoorRun()
            if binding is None:
                run_input.update(owned or {})
                yield run
                return
            await apply_binding_injections(app, binding, run_input)
            run_input.update(owned or {})
            with deferred_binding_scope(binding, run_input, door_id):
                yield run
            if run.succeeded:
                await apply_binding_updates(app, binding, run_input, run.result, door_id)
    finally:
        _door_arguments.reset(owned_token)
        _binding_scope_armed.reset(armed_token)


__all__ = ["DoorRun", "door_arguments", "door_run", "nested_in_open_run", "outermost_run"]
