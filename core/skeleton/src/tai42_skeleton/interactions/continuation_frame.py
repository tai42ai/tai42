"""The frame a park's continuation work runs in, whoever drives it.

The frame binds the park's identity, its ``continuation`` door, the records it runs under, its origin and lineage and
its caller-ask landing, and tells the driver whether the platform redelivers the work.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager

from tai42_contract.doors import DoorDeclaration
from tai42_contract.interactions import (
    CallerAskLanding,
    declare_caller_ask_landing,
    reset_chained_resume,
    reset_drive_redelivery,
    set_chained_resume,
    set_drive_redelivery,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.states import StateContext
from tai42_kit.utils.detached_util import mark_detached_run, reset_detached_run

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.runs.chokepoint import resume_lineage, resume_origin
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.tools.stage_frames import record_frames_bound

#: The door a parked or deferred run resumes through, under the identity it captured.
CONTINUATION_DOOR = DoorDeclaration(
    name="continuation",
    identity="continuation",
    thread="one-shot",
    may_start=("tool-run", "model-call"),
    studio_page="interactions",
    owner=__name__,
)


def continuation_state(park_context: StateContext | None) -> StateContext:
    """The context a park's continuation work runs under: the park's captured context under the ``continuation`` door.

    The park's candidates, thread, actor, turn and inbound are kept; a park that captured no
    context resumes with no subject, no thread and no actor. ``run`` is the ambient context's, never
    the park's: only an outermost dispatch deposits it, so work done inside an open dispatch names
    that dispatch's row.
    """
    ambient = current_state_context()
    run = ambient.run if ambient is not None else None
    if park_context is None:
        return StateContext(door=CONTINUATION_DOOR.name, candidates=None, thread=None, run=run)
    return park_context.model_copy(update={"door": CONTINUATION_DOOR.name, "run": run})


@asynccontextmanager
async def continuation_frame(
    identity: str | None,
    fingerprint: str | None,
    park_context: StateContext | None,
    record_frames: Iterable[RecordFrame],
) -> AsyncIterator[None]:
    """The ``continuation`` door's deposit: the park's identity rebound, its context under ``continuation``.

    ``identity`` is ``None`` for work captured with none: with access control on it is refused, as naming no key.
    ``record_frames`` are the records the park's run is dispatched under, in force inside in place of those around it.

    Every act that runs as the park's run, or as a deferred call's, enters it once, at its root.
    """
    async with bind_execution_identity(
        identity, bound_fingerprint=fingerprint or "", door=CONTINUATION_DOOR.name, owner=None
    ):
        with continuation_context(park_context, record_frames):
            yield


@contextmanager
def continuation_context(park_context: StateContext | None, record_frames: Iterable[RecordFrame]) -> Iterator[None]:
    """The part of :func:`continuation_frame` that binds no identity: the park's context and the records it is under."""
    with state_context(continuation_state(park_context)), record_frames_bound(record_frames):
        yield


@asynccontextmanager
async def continuation_scope(
    identity: str,
    fingerprint: str | None,
    interaction_id: str,
    park_context: StateContext | None,
    caller_ask_landing: CallerAskLanding | None,
    chain_keys: Sequence[str],
    record_frames: Iterable[RecordFrame],
    *,
    receives_outcome: bool,
    unbound: bool = False,
) -> AsyncIterator[None]:
    """Bind the frame a park's continuation work runs in: its identity, door, origin, lineage and landing.

    Each resume path to a park's continuation work enters this frame once, at its root. It enters
    the ``continuation`` door's deposit (:func:`continuation_frame`: the park's stored execution
    ``identity`` rebound, never the answerer's, and its captured ``StateContext`` re-deposited under
    the ``continuation`` door, so the resumed run's writes land on the park's subject, its actor
    kept, under its ``record_frames``), names ``resume_origin(interaction_id)``, deposits
    ``resume_lineage(chain_keys)`` — the chained calls the park recorded it is nested under, whose chain-delivery
    fires the resume authorization admits inside this frame — and RE-ESTABLISHES the park's caller-ask landing, the
    door's declaration the park stored. A caller-ask landing is declared by a door, or by a run that
    takes the questions of a run it holds; the declaration in force is that of whoever waits for the
    outcome, so a resumer that waits declares its own over this one, and a resume with nobody waiting
    goes on under the door's.

    ``receives_outcome`` says a resumer waits for the work's outcome. With one the frame stays the
    resumer's, whose routing and nesting are what the run it answers records of it; without one nothing
    waits, so no chain routing and no nesting of the surrounding context is in force. Where the resumed
    run is nested is its driver's to name. Without one the work is also flagged
    detached, so a set synchronous turn budget never cancels a legitimately long out-of-band resume, and
    the driver is told the platform redelivers it (:func:`~tai42_contract.interactions.drive_is_redelivered`);
    with one it is told nobody does.

    ``unbound`` binds no identity and no record, for a park whose identity was refused: it is ended inside, and nothing
    starts as it.
    """
    detached_token = None if receives_outcome else mark_detached_run()
    routing_token = None if receives_outcome else set_chained_resume(None)
    redelivery_token = set_drive_redelivery(not receives_outcome)
    try:
        async with AsyncExitStack() as frame:
            if unbound:
                frame.enter_context(continuation_context(park_context, ()))
            else:
                await frame.enter_async_context(continuation_frame(identity, fingerprint, park_context, record_frames))
            with (
                resume_origin(interaction_id),
                resume_lineage(chain_keys),
                declare_caller_ask_landing(caller_ask_landing),
            ):
                yield
    finally:
        reset_drive_redelivery(redelivery_token)
        if routing_token is not None:
            reset_chained_resume(routing_token)
        if detached_token is not None:
            reset_detached_run(detached_token)


__all__ = [
    "CONTINUATION_DOOR",
    "continuation_context",
    "continuation_frame",
    "continuation_scope",
    "continuation_state",
]
