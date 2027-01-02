"""The reserved schedule job kwargs and the worker pop that turns them back into state context.

A scheduled fire carries its subject and its door-layer state binding under reserved job
kwargs; the worker pop turns them back into a
:class:`~tai42_contract.states.StateSubject` context and a deposited
:class:`~tai42_contract.tools.ToolInvocation` state binding.

A schedule fire runs on a worker that sees only the job kwargs, so "this is a
schedule, keyed on this subject, applying this binding" is stamped where it is KNOWN (at
creation, by the create door and the backend ``schedule_task`` wrapper) and read back where
it is USED (at the fire, by the worker). Homed in kit because the
execution backends below the skeleton stamp and pop these and never import tai42-skeleton;
the skeleton's write chokepoint reads the deposited context, and its dispatch chokepoint
reads the deposited binding, not these args.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, get_args

from tai42_contract.backend.scheduling import SCHEDULE_NAME_KEY
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.interactions import RunFollowUp
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.ownership import RecordFrame
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateBinding, StateContext, StateSubject

from tai42_kit.utils.state_context import state_context, subject_candidates

# The reserved namespace every schedule-door job kwarg lives under. The platform STAMPS each
# one from a validated input and REFUSES any caller-supplied key in this namespace, so a caller can
# never forge one; the ``backend_`` prefix also keeps them from colliding with a tool parameter.
RESERVED_SCHEDULE_PREFIX = "backend_schedule_"

# The reserved request-field key the door binding rides as a plain (unprefixed) job kwarg between the
# create door and the ``schedule_task`` preparer. Like the prefixed namespace it is stamped by the
# platform from a validated field, never a tool kwarg, so the refusal rule covers it too.
SCHEDULE_STATE_BINDING_REQUEST_KEY = "state_binding"


class ReservedScheduleKeyError(ValueError):
    """A caller supplied a reserved schedule-door key the platform alone may stamp.

    Raised by :func:`assert_no_reserved_schedule_keys`, whose message names the offending key, and by
    :func:`assert_platform_schedule_write`; the skeleton's create door maps it to its
    ``BadRequestError`` (a 400) and a backend task preparer lets it propagate as the loud refusal a
    forged deferred fire deserves.
    """


def is_reserved_schedule_key(key: str) -> bool:
    """Whether ``key`` is a job kwarg the platform alone stamps, never a tool's argument.

    The contract's ``SCHEDULE_NAME_KEY`` rides the reserved prefix but is the caller's own input.
    """
    return key.startswith(RESERVED_SCHEDULE_PREFIX) and key != SCHEDULE_NAME_KEY


def assert_no_reserved_schedule_keys(kwargs: dict[str, Any]) -> None:
    """Refuse any caller-supplied reserved schedule-door key in ``kwargs``, raising loudly if one is present.

    Every reserved door kwarg — any :func:`is_reserved_schedule_key`, plus the plain
    :data:`SCHEDULE_STATE_BINDING_REQUEST_KEY` — is STAMPED by the platform from a validated field. A
    caller one could forge the fire's subject, identity, binding or contract, so it is refused. The exact
    ``backend_schedule`` cadence key does not match the door prefix and so is never a reserved key.

    The one refusal rule for every door that enqueues a backend job: the create door calls it before
    it stamps the validated door signals, and a background/task preparer calls it before it stamps the
    ambient fire — so a forged key can never survive to the worker's ``backend_fire`` pop.
    """
    for key in kwargs:
        if is_reserved_schedule_key(key):
            raise ReservedScheduleKeyError(
                f"{key!r} is a reserved schedule door key stamped by the platform, not a tool kwarg"
            )
    if SCHEDULE_STATE_BINDING_REQUEST_KEY in kwargs:
        raise ReservedScheduleKeyError(
            f"{SCHEDULE_STATE_BINDING_REQUEST_KEY!r} is a reserved schedule key set from the request "
            "field, not a tool kwarg"
        )


# The ambient marker of the platform's own schedule write: laid by a platform door around the ONE
# ``run_tool`` that dispatches a backend's schedule write, after that door decided the reserved
# ``backend_schedule_*`` kwargs and the ownership it carries — the create door around the
# ``<tool>_schedule_task`` branch, the backup restore around ``backend_import_schedules``. A caller who
# names either tool directly at the run-tool/MCP edge reaches it with no marker on the stack. ``False``
# outside one; a contextvar so it flows through the in-process dispatch (and, if that dispatch is
# thread-offloaded, its copied context).
_platform_schedule_write: ContextVar[bool] = ContextVar("tai42_platform_schedule_write", default=False)


def in_platform_schedule_write() -> bool:
    """Whether the current dispatch is the platform's own schedule write. A plain read, never raises."""
    return _platform_schedule_write.get()


@contextmanager
def platform_schedule_write() -> Iterator[None]:
    """Mark the wrapped dispatch as the platform's own schedule write.

    A platform door enters this around the ``run_tool`` that dispatches a backend's schedule write once
    it has decided the reserved ``backend_schedule_*`` kwargs and the ownership the write carries, so
    the backend can trust them. Resets in a ``finally`` (token discipline).
    """
    token = _platform_schedule_write.set(True)
    try:
        yield
    finally:
        _platform_schedule_write.reset(token)


def assert_platform_schedule_write() -> None:
    """Refuse a backend schedule write entered outside the platform's own schedule write.

    The ``schedule_task`` branch preparer and ``backend_import_schedules`` write the reserved
    ``backend_schedule_*`` kwargs the fire pops and honours as identity, binding and contract, and the
    record's ownership, as they were handed; only a platform door that decided them enters
    :func:`platform_schedule_write`. A caller who names either tool directly at the run-tool/MCP edge
    is refused loudly (the reserved-key error family), so a forged reserved key or ownership never
    reaches a stored schedule.
    """
    if not in_platform_schedule_write():
        raise ReservedScheduleKeyError(
            "this dispatch is not the platform's own schedule write; it was dispatched directly, so its "
            "reserved schedule keys and ownership cannot be trusted"
        )


# The reserved job kwarg a scheduled fire carries its subject under. Stamped by the create door
# from the top-level ``subject`` door field, so a caller can never forge it; namespaced under the
# ``backend_`` dispatch-kwarg convention so it cannot collide with a tool parameter. The subject
# never rides ``tool_kwargs`` — a tool's own ``subject`` argument is the tool's alone.
SCHEDULE_SUBJECT_ARG = "backend_schedule_subject"

# The reserved job kwarg a scheduled fire carries its door-layer state binding under.
# Stamped server-side by the backend ``schedule_task`` wrapper (only when ``scheduled=True``)
# under the same ``backend_`` convention from the create door's plain request key, which is POPPED
# at the stamp so the binding never reaches the base tool (tools stay pure).
SCHEDULE_STATE_BINDING_ARG = "backend_schedule_state_binding"

# The reserved job kwargs a scheduled fire carries its firing identity and door contract under. The
# identity is the schedule's ``runs_as`` key and its per-mint fingerprint, derived at CREATE — the raw
# key never enters the queue in any other form — and absent on a schedule created with access control
# off. The contract is the four door jqs the fire evaluates.
SCHEDULE_RUNS_AS_ARG = "backend_schedule_runs_as"
SCHEDULE_RUNS_AS_FINGERPRINT_ARG = "backend_schedule_runs_as_fingerprint"
SCHEDULE_CONTRACT_ARG = "backend_schedule_contract"

# The reserved job kwarg a scheduled fire of a tool carries its retry choice under, a retry level's value.
SCHEDULE_RETRY_ARG = "backend_schedule_retry"

# The reserved job kwarg every scheduled job carries, the plain one's included: the schedule door's
# signal, the schedule's name. Stamped by the schedule writer from the record it stores
# (:func:`~tai42_kit.backend.schedule_writes.fired_kwargs`), so the worker's fire deposits the
# ``schedule`` door on a job that carries no other door signal and records a failed fire on the
# schedule it names.
SCHEDULE_DOOR_ARG = "backend_schedule_door"

# The reserved job kwarg every scheduled job carries the kind of its target under, ``tool``, ``session`` or
# ``agent``, stamped by the schedule writer from the record it stores beside the target's name, which rides the
# backend's tool-name argument.
SCHEDULE_TARGET_KIND_ARG = "backend_schedule_target_kind"

# The reserved job kwarg a schedule at a session or an agent carries its stored input under, ``{text,
# attachments}``: the input each fire delivers where no start program builds one, and the document one reads.
SCHEDULE_INPUT_ARG = "backend_schedule_input"

# The reserved job kwarg a background task's job, and the callback after it, carries its submitter's
# deposited state context under, whole: the worker deposits it under the ``continuation`` door. Inside
# the reserved namespace, so a caller's forged one is refused at enqueue.
FORWARDED_STATE_CONTEXT_ARG = "backend_schedule_forwarded_context"

# The reserved job kwarg a background task's job, and the callback after it, carries the record frames its
# submitter ran under, outermost first: the worker runs the job under the same records.
FORWARDED_RECORD_FRAMES_ARG = "backend_schedule_forwarded_record_frames"

# The reserved job kwarg a background task's job with a callback carries what follows its run where the run
# pauses: the callback chained to the job reads the job's own result, and a paused run's end is not one.
FOLLOW_UP_ARG = "backend_schedule_follow_up"

# The reserved job kwarg a background task's job carries the run that waits for it under.
WAITING_RUN_ARG = "backend_schedule_waiting_run"

# The reserved job kwarg of the job that runs the callback of a paused run: the callback and the run's end.
FOLLOWED_END_ARG = "backend_schedule_followed_end"

# The reserved schedule-door kwargs the CREATE door stamps onto a recurring fire's arguments before
# it dispatches ``<tool>_schedule_task`` (the subject, the firing identity pair, the door contract, the
# retry choice and the state binding, which rides its plain request key and is re-stamped INSIDE the branch).
# They reach the branch as validated dispatch kwargs, so every backend's schedule branch must widen its
# signature to accept them (each optional, defaulting absent) or the tool binding refuses them as
# unexpected — the worker's ``backend_fire`` pop reads them back off the stored job. One kit
# definition the three backends compose beside their own ``*_SCHEDULE_OPTS`` so the reserved set is
# never hand-copied per backend.
SCHEDULE_STAMPED_DOOR_OPTS: dict[str, Any] = {
    SCHEDULE_SUBJECT_ARG: dict[str, Any] | None,
    SCHEDULE_RUNS_AS_ARG: str | None,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG: str | None,
    SCHEDULE_CONTRACT_ARG: dict[str, Any] | None,
    SCHEDULE_RETRY_ARG: str | None,
    SCHEDULE_STATE_BINDING_REQUEST_KEY: dict[str, Any] | None,
}


def pop_schedule_door(kwargs: dict[str, Any]) -> str | None:
    """Strip :data:`SCHEDULE_DOOR_ARG` from ``kwargs``: the name of the schedule the job fires, ``None`` for no fire.

    Mutates ``kwargs`` in place so the reserved kwarg never reaches the tool. A value other than a
    non-empty string raises loudly — the platform stamps nothing else.
    """
    raw = kwargs.pop(SCHEDULE_DOOR_ARG, None)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise TypeError(f"{SCHEDULE_DOOR_ARG!r} must be the schedule's name when stamped, got {raw!r}")
    return raw


def pop_schedule_target_kind(kwargs: dict[str, Any]) -> ConversationTargetKind | None:
    """Strip :data:`SCHEDULE_TARGET_KIND_ARG` from ``kwargs``: the kind of the target the job fires, ``None`` for none.

    Mutates ``kwargs`` in place so the reserved kwarg never reaches the tool. A value that names no target kind raises
    loudly — the platform stamps nothing else.
    """
    raw = kwargs.pop(SCHEDULE_TARGET_KIND_ARG, None)
    if raw is None:
        return None
    if raw not in get_args(ConversationTargetKind):
        raise TypeError(f"{SCHEDULE_TARGET_KIND_ARG!r} must name a target kind when stamped, got {raw!r}")
    return raw


def pop_schedule_input(kwargs: dict[str, Any]) -> SessionInput | None:
    """Strip :data:`SCHEDULE_INPUT_ARG` from ``kwargs`` and parse it into a :class:`SessionInput`.

    Returns ``None`` when the job carries none. Mutates ``kwargs`` in place so the reserved kwarg never reaches the
    tool. A malformed value raises loudly.
    """
    raw = kwargs.pop(SCHEDULE_INPUT_ARG, None)
    if raw is None:
        return None
    if isinstance(raw, SessionInput):
        return raw
    return SessionInput.model_validate(raw)


def pop_schedule_subject(kwargs: dict[str, Any]) -> StateSubject | None:
    """Strip :data:`SCHEDULE_SUBJECT_ARG` from ``kwargs`` and parse it into a :class:`StateSubject`.

    Returns ``None`` when the job carries none. Mutates ``kwargs`` in place so the popped
    dispatch kwarg never reaches the tool. A malformed value raises loudly — a
    stamped-but-unparseable subject is a bug, never a silent skip.
    """
    raw = kwargs.pop(SCHEDULE_SUBJECT_ARG, None)
    if raw is None:
        return None
    if isinstance(raw, StateSubject):
        return raw
    return StateSubject.model_validate(raw)


def pop_schedule_state_binding(kwargs: dict[str, Any]) -> StateBinding | None:
    """Strip :data:`SCHEDULE_STATE_BINDING_ARG` from ``kwargs`` and parse it into a :class:`StateBinding`.

    Returns ``None`` when the job carries none. Mutates ``kwargs`` in place so the reserved
    kwarg never reaches the tool. A malformed value raises loudly — a stamped-but-unparseable
    binding is a bug, never a silent skip.
    """
    raw = kwargs.pop(SCHEDULE_STATE_BINDING_ARG, None)
    if raw is None:
        return None
    if isinstance(raw, StateBinding):
        return raw
    return StateBinding.model_validate(raw)


def pop_schedule_execution_identity(kwargs: dict[str, Any]) -> tuple[str, str] | None:
    """Strip the reserved ``runs_as``/fingerprint pair from ``kwargs``, or ``None`` when absent.

    Returns ``(runs_as, fingerprint)`` — the key the scheduled fire binds and its per-mint identity;
    ``None`` for a schedule created with access control off. Both keys are stamped together or not
    at all; one present without the other is a stamped-but-corrupt job and raises loudly, never a
    silent half-identity.
    """
    runs_as = kwargs.pop(SCHEDULE_RUNS_AS_ARG, None)
    fingerprint = kwargs.pop(SCHEDULE_RUNS_AS_FINGERPRINT_ARG, None)
    if runs_as is None and fingerprint is None:
        return None
    if not isinstance(runs_as, str) or not isinstance(fingerprint, str):
        raise TypeError(
            f"a scheduled fire's runs_as identity needs both {SCHEDULE_RUNS_AS_ARG!r} and "
            f"{SCHEDULE_RUNS_AS_FINGERPRINT_ARG!r} as strings, got {runs_as!r} / {fingerprint!r}"
        )
    return runs_as, fingerprint


def pop_schedule_contract(kwargs: dict[str, Any]) -> ParkableDoorMixin | None:
    """Strip :data:`SCHEDULE_CONTRACT_ARG` from ``kwargs`` and parse it into a :class:`ParkableDoorMixin`.

    Returns ``None`` when the job carries none. Mutates ``kwargs`` in place so the reserved kwarg never
    reaches the tool. A malformed value raises loudly — a stamped-but-unparseable contract is a bug.
    """
    raw = kwargs.pop(SCHEDULE_CONTRACT_ARG, None)
    if raw is None:
        return None
    if isinstance(raw, ParkableDoorMixin):
        return raw
    return ParkableDoorMixin.model_validate(raw)


def pop_schedule_retry(kwargs: dict[str, Any]) -> RetryLevel | None:
    """Strip :data:`SCHEDULE_RETRY_ARG` from ``kwargs``: the choice the fire's tool call is made at.

    Returns ``None`` when the job carries none. Mutates ``kwargs`` in place so the reserved kwarg never
    reaches the tool. A value naming no choice raises loudly.
    """
    raw = kwargs.pop(SCHEDULE_RETRY_ARG, None)
    return None if raw is None else RetryLevel(raw)


def pop_forwarded_state_context(kwargs: dict[str, Any]) -> StateContext | None:
    """Strip :data:`FORWARDED_STATE_CONTEXT_ARG` from ``kwargs`` and parse it into a :class:`StateContext`.

    Returns ``None`` when the job carries none. Mutates ``kwargs`` in place so the reserved kwarg never
    reaches the tool. A malformed value raises loudly.
    """
    raw = kwargs.pop(FORWARDED_STATE_CONTEXT_ARG, None)
    if raw is None:
        return None
    if isinstance(raw, StateContext):
        return raw
    return StateContext.model_validate(raw)


def pop_forwarded_record_frames(kwargs: dict[str, Any]) -> tuple[RecordFrame, ...]:
    """Strip :data:`FORWARDED_RECORD_FRAMES_ARG` from ``kwargs`` and parse it into the frames, outermost first.

    Returns an empty tuple when the job carries none. Mutates ``kwargs`` in place so the reserved kwarg never
    reaches the tool. A malformed value raises loudly.
    """
    return tuple(RecordFrame.model_validate(frame) for frame in kwargs.pop(FORWARDED_RECORD_FRAMES_ARG, ()))


def pop_follow_up(kwargs: dict[str, Any]) -> RunFollowUp | None:
    """Strip :data:`FOLLOW_UP_ARG` from ``kwargs`` and parse it into a :class:`RunFollowUp`, ``None`` for none.

    Mutates ``kwargs`` in place so the reserved kwarg never reaches the tool. A malformed value raises loudly.
    """
    raw = kwargs.pop(FOLLOW_UP_ARG, None)
    return None if raw is None else RunFollowUp.model_validate(raw)


#: The registry name of the schedule door.
SCHEDULE_DOOR_NAME = "schedule"


@contextmanager
def schedule_subject_context(subject: StateSubject | None) -> Iterator[None]:
    """Enter the ``schedule``-door :func:`state_context` keyed on ``subject`` (``None``: no subject resolved).

    The context names no ``actor``: the fire runs bound to the schedule's ``runs_as`` key, and its
    context records the schedule door, not that key. The schedule door's deposit, entered once per fire by
    :func:`tai42_kit.backend.schedule_fire.fire_schedule_door` and
    :func:`tai42_kit.backend.schedule_fire.fire_schedule_input`.
    """
    candidates = subject_candidates(subject)
    with state_context(StateContext(door=SCHEDULE_DOOR_NAME, candidates=candidates, thread=None, actor=None)):
        yield
