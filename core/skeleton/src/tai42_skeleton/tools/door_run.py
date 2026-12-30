"""The outermost run a door starts: the binding guard, the run's stage scope and the door's state binding.

The dispatch chokepoint enters :func:`door_run` once, around a door's outermost dispatch. Inside it
every dispatch is NESTED: the guard is armed, so a nested dispatch applies no binding of its own.
The door's binding applies ONCE, here: it is settled and its injections write the run input before the
run, what it settled to is deposited for the span so a park deep inside captures it, and the updates
apply after a clean terminal the door observed. A run that ends well, fails or is stopped with
a question asked under its binding closes its update set first, so the question's own end writes
none of it. A door that starts no run deposits nothing: no later end is its own, so its updates read
the result it observes alone. The arguments a door owns are written over the run input after the
injections, so no binding sets them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from tai42_contract.conversations import TurnSupersededError
from tai42_contract.interactions import (
    DeferredBinding,
    ParkSignal,
    current_deferred_binding,
    deferred_binding_scope,
)
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_skeleton.tools.stage_frames import run_stage_scope
from tai42_skeleton.tools.state_binding import (
    apply_binding_injections,
    apply_binding_updates,
    close_update_set,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from tai42_contract.interactions import BindingInForce
    from tai42_contract.states import SettledAttach

    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.tools.state_binding import RunAttach


logger = logging.getLogger(__name__)

# The longest a failed or stopped run waits for its update set to close: one insert, behind at most one
# transaction that writes the same set.
_CLOSE_TIMEOUT_SECONDS = 10.0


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

    Updates apply ONLY on a clean output. A park signal
    (:data:`~tai42_contract.interactions.ParkSignal`) is not one, so it applies no updates
    (its injections, which ran before the run, still stand). A run that answered a failed call's result
    (:meth:`observe_failure`) has ended, and applies none either. A raise inside the run unwinds before
    :meth:`observe`, so a run that raised or was stopped applies none.
    """

    def __init__(self) -> None:
        """Start with no observed terminal."""
        self.result: object = None
        self.succeeded: bool = False
        self.failed: bool = False
        #: The attaches of the door's binding as this run settled them.
        self.attaches: list[SettledAttach] = []

    def observe(self, result: object) -> None:
        """Record the run's terminal ``result``; a park signal is not a success."""
        self.result = result
        self.succeeded = not isinstance(result, ParkSignal)

    def observe_failure(self) -> None:
        """Record that the run ended on a failed call's result."""
        self.failed = True

    def observe_park(self) -> None:
        """Record a park the door recognized by other means than its result's type — never a success."""
        self.succeeded = False


def _leaves_updates_to_close(in_force: BindingInForce) -> bool:
    """Whether a question took the binding, so its end may come later and find updates to write."""
    deferred = in_force.deferred
    return in_force.taken and deferred is not None and any(attach.updates for attach in deferred.attaches)


async def _close_after_stop(app: TaiMCP, update_set: str) -> None:
    """Close the ``update_set`` of a failed or stopped run, logging a close that does not finish."""
    try:
        await close_update_set(app, update_set)
    except (asyncio.CancelledError, Exception):
        logger.exception(
            "the state updates of run %s, which did not end well, are not closed; a question it left open may write "
            "them",
            update_set,
        )
        raise


@asynccontextmanager
async def _binding_held_for(app: TaiMCP, deferred: DeferredBinding, run: DoorRun) -> AsyncIterator[None]:
    """Put ``deferred`` in force for the span of ``run`` and close its update set where the run ends in it.

    A run that paused keeps its set open for the end its question reaches. A run that failed, was cancelled or handed
    over to a newer turn closes it through every cancellation, within a time limit, and then raises what stopped it; a
    close that did not finish is noted on that. So does a run that ended well and is stopped while its set closes.
    """
    with deferred_binding_scope(deferred) as in_force:
        try:
            yield
            if (run.succeeded or run.failed) and _leaves_updates_to_close(in_force):
                await close_update_set(app, deferred.update_set)
        except (asyncio.CancelledError, TurnSupersededError, Exception) as stopped:
            if not _leaves_updates_to_close(in_force):
                raise
            await finish_after_failure(
                _close_after_stop(app, deferred.update_set),
                stopped,
                timeout_seconds=_CLOSE_TIMEOUT_SECONDS,
                what="the close of the run's state updates",
            )


@asynccontextmanager
async def door_run(
    app: TaiMCP, binding: list[RunAttach], run_input: dict[str, Any], door_id: str, *, run_delivery_id: str | None
) -> AsyncIterator[DoorRun]:
    """Open the door's outermost run around the caller's drive, yielding its :class:`DoorRun`.

    ``run_delivery_id`` is the delivery identity of the run the door starts, ``None`` where it starts none.
    Arms the binding guard and opens the run's own stage frame stack for the span. With a
    ``binding``: it is settled and its injections write ``run_input`` in place before the drive, the
    settled attaches (with the post-injection input, ``door_id`` and the run) are deposited for the span,
    around them the binding in force where it reads that run's end too,
    and their updates apply over the observed result after a clean terminal — one drive, one apply.
    Where a question took the binding and the run ended without pausing, the run's update set is closed
    before the updates apply and before a failure, a cancellation or a hand-over is raised: what the
    question ends with writes none of it. A live apply that fails leaves the set closed. Where the door
    starts no run the binding is not deposited, and what is in force stays. An empty ``binding`` applies
    nothing.
    The arguments the door owns (:func:`door_arguments`) are then written over ``run_input``, and no
    run the drive starts takes them again.
    """
    owned = _door_arguments.get()
    armed_token = _binding_scope_armed.set(True)
    owned_token = _door_arguments.set(None)
    try:
        with run_stage_scope():
            run = DoorRun()
            if not binding:
                run_input.update(owned or {})
                yield run
                return
            run.attaches = await apply_binding_injections(app, binding, run_input)
            run_input.update(owned or {})
            if run_delivery_id is None:
                yield run
            else:
                around = current_deferred_binding()
                # Built unvalidated: validation copies the input, and the dispatch still takes the argument
                # that chooses a connection out of it.
                deferred = DeferredBinding.model_construct(
                    attaches=run.attaches,
                    run_input=run_input,
                    door_id=door_id,
                    run_delivery_id=run_delivery_id,
                    around=around if around is not None and around.run_delivery_id == run_delivery_id else None,
                )
                async with _binding_held_for(app, deferred, run):
                    yield run
            if run.succeeded:
                await apply_binding_updates(app, run.attaches, run_input, run.result, door_id)
    finally:
        _door_arguments.reset(owned_token)
        _binding_scope_armed.reset(armed_token)


__all__ = ["DoorRun", "door_arguments", "door_run", "nested_in_open_run", "outermost_run"]
