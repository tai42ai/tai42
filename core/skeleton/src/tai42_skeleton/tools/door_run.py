"""The outermost run a door starts: the binding guard, the run's stage scope and the door's state binding.

Every door that starts a run enters :func:`door_run` once around it — the dispatch chokepoint for
its outermost dispatch, and a door that drives its target itself (an agent drive) around that
drive. Inside it every dispatch is NESTED: the guard is armed, so a nested dispatch applies no
binding of its own. The door's binding applies ONCE, here: injections write the run input before
the run, the merged binding is deposited for the span so a park deep inside captures it, and the
updates apply after a clean terminal the door observed. The door's declared result check judges
that terminal here too, before any update, so a refusal is the run's own failed terminal.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from tai42_contract.interactions import ResumeBuffered, SuspendedInteraction

from tai42_skeleton.tools.result_check import apply_result_check
from tai42_skeleton.tools.stage_frames import run_stage_scope
from tai42_skeleton.tools.state_binding import apply_binding_injections, apply_binding_updates, deferred_binding_scope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tai42_contract.states import StateBinding
    from tai42_contract.tools import ResultCheck

    from tai42_skeleton.app.server import TaiMCP


# Armed for the span of a door's run, so a NESTED dispatch (a tool the run itself dispatches) never
# applies a binding — the door's binding is applied ONCE, around the outermost run.
_binding_scope_armed: ContextVar[bool] = ContextVar("tai42_binding_scope_armed", default=False)


def outermost_run() -> bool:
    """Whether no door run is open yet: a dispatch made now is the outermost run of its door."""
    return not _binding_scope_armed.get()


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
    app: TaiMCP,
    binding: StateBinding | None,
    run_input: dict[str, Any],
    door_id: str,
    result_check: ResultCheck | None = None,
) -> AsyncIterator[DoorRun]:
    """Open the door's outermost run around the caller's drive, yielding its :class:`DoorRun`.

    Arms the binding guard and opens the run's own stage frame stack for the span. With a
    ``binding``: its injections write ``run_input`` in place before the drive, the binding (with the
    post-injection input and ``door_id``) is deposited for the span, and its updates apply over the
    observed result after a clean terminal — one drive, one apply. ``None`` applies nothing.

    ``result_check`` is the door's declared check over the observed result, applied after every clean
    terminal, with or without a ``binding``, and before the updates; a refusal raises the run's
    failed terminal (:func:`~tai42_skeleton.tools.result_check.apply_result_check`) from inside the
    run, so whatever records the run sees the failure, and no update applies.
    """
    armed_token = _binding_scope_armed.set(True)
    try:
        with run_stage_scope():
            run = DoorRun()
            if binding is None:
                yield run
            else:
                await apply_binding_injections(app, binding, run_input)
                with deferred_binding_scope(binding, run_input, door_id):
                    yield run
            if run.succeeded:
                await apply_result_check(result_check, run.result)
                if binding is not None:
                    await apply_binding_updates(app, binding, run_input, run.result, door_id)
    finally:
        _binding_scope_armed.reset(armed_token)


__all__ = ["DoorRun", "door_run", "outermost_run"]
