"""What an outermost tool dispatch starts, and whether the door it entered through may start it.

Read before its row opens: the door context the entering door deposited (:func:`entering_door_context`,
the dispatch gate's read of the door at every dispatch too), and, at the outermost dispatch alone, the
run kind the dispatched tool declares and the door's ``may_start``.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_contract.doors import DoorMayNotStartError, MissingDoorContextError, UndeclaredDoorError
from tai42_kit.doors import lookup_door

from tai42_skeleton.states.context import current_state_context

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from tai42_contract.doors import DoorRunKind
    from tai42_contract.states import StateContext
    from tai42_contract.tools import ToolRunKind


# Armed around the detached run of a background submit, which its door must be declared to start as
# ``tool-submit``; read at the outermost dispatch alone.
_detached_submit: ContextVar[bool] = ContextVar("tai42_detached_submit_run", default=False)


@contextmanager
def detached_submit_run() -> Iterator[None]:
    """Mark the dispatch the wrapped block starts as the detached run of a background submit."""
    token = _detached_submit.set(True)
    try:
        yield
    finally:
        _detached_submit.reset(token)


@dataclass(frozen=True, slots=True)
class AdmittedRun:
    """An outermost dispatch its door may start: the run kind its tool declares, under the entering door's context."""

    kind: ToolRunKind
    context: StateContext


def door_member_of(kind: ToolRunKind, *, detached_submit: bool) -> DoorRunKind:
    """The ``may_start`` member a dispatch of run kind ``kind`` needs.

    ``model-call`` for a ``model-call`` run, ``tool-submit`` for the detached run of a background
    submit, ``tool-run`` for every other.
    """
    if kind == "model-call":
        return "model-call"
    return "tool-submit" if detached_submit else "tool-run"


def entering_door_context(key: str) -> StateContext:
    """The context the door a dispatch of ``key`` entered through deposited.

    Raises :class:`~tai42_contract.doors.MissingDoorContextError` where no door deposited one — a
    code path that bypassed its door.
    """
    context = current_state_context()
    if context is None:
        raise MissingDoorContextError(f"a dispatch of tool {key!r}")
    return context


async def admit_outermost_dispatch(key: str, run_kind: Callable[[str], Awaitable[ToolRunKind]]) -> AdmittedRun:
    """Admit the outermost dispatch of ``key`` through the door its context names.

    ``run_kind`` answers the run kind the tool registered under ``key`` declares. The dispatch
    starts a ``model-call`` where its tool declares that run kind, else a ``tool-submit`` inside
    :func:`detached_submit_run`, else a ``tool-run``.

    Raises :class:`~tai42_contract.doors.MissingDoorContextError` where no door deposited a
    context — a code path that bypassed its door — before the door registry is read, and
    :class:`~tai42_contract.doors.DoorMayNotStartError` where the door's ``may_start`` does not
    hold what the dispatch starts, or the registry does not hold the door.
    """
    context = entering_door_context(key)
    kind = await run_kind(key)
    member = door_member_of(kind, detached_submit=_detached_submit.get())
    try:
        declaration = lookup_door(context.door)
    except UndeclaredDoorError as exc:
        raise DoorMayNotStartError(member, context.door) from exc
    if member not in declaration.may_start:
        raise DoorMayNotStartError(member, context.door)
    return AdmittedRun(kind=kind, context=context)
