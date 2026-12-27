"""The state context the direct tool doors deposit with a caller's named subject.

The synchronous run-tool door, the background-submit run, the MCP ``tools/call`` edge and the
model-call door all start a run for a caller who may name its own subject. Each deposits
the same ambient :class:`~tai42_contract.states.StateContext` under the door the request entered
through — the route's door the door table deposited at entry, or the MCP surface's (``mcp`` or
``sub-mcp``) — with the acting principal as ``actor`` and the named subject as the one resolvable
candidate (``None``: the request named none), so an async park of the run indexes under that
subject and a later run on the same subject finds and resumes it. Homing the deposit here keeps the doors from
carrying per-door copies that drift.

The three live doors (the synchronous run-tool door, the MCP edge, the model-call door) wrap their
run in :func:`live_door_scope` — the run attribution and the subject context, both read from the
identity the door bound; the run-tool door and the MCP edge refuse a failed outcome holding a lone
surrogate or nested past the deepest answer through :func:`unencodable_outcome`.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any

from tai42_contract.access_control import acting_principal
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.states import StateContext, SubjectCandidates

from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.tools.run_value import ToolResultEncodingError, find_unencodable_place

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from tai42_contract.states import StateSubject

logger = logging.getLogger(__name__)


def entered_door() -> str:
    """The name of the door the current request entered through, as its entry deposited it.

    Raises :class:`MissingDoorContextError` when no door deposited a context: the caller's code
    path bypassed its door.
    """
    context = current_state_context()
    if context is None:
        raise MissingDoorContextError("a direct run door")
    return context.door


def api_state_context_value(door: str, subject: StateSubject | None, actor: str | None) -> StateContext:
    """The :class:`StateContext` a direct door deposits for ``subject`` under ``door``.

    The single source of the shape: :func:`api_state_context` deposits it around a live run, and the
    background-submit door stores it on a crash-resume record so the re-drive replays under the same
    door and subject. Both reach it here, so the stored context can never drift from the deposited one.
    """
    candidates = (
        None
        if subject is None
        else SubjectCandidates(
            target_kind=subject.target_kind,
            target_name=subject.target_name,
            by_kind={subject.kind: subject.key},
        )
    )
    return StateContext(door=door, candidates=candidates, thread=None, actor=actor)


def api_state_context(door: str, subject: StateSubject | None, actor: str | None) -> AbstractContextManager[None]:
    """Deposit the direct door's :class:`StateContext` for ``subject`` under ``door`` around the wrapped run.

    ``actor`` is the acting principal (``None`` for an unauthenticated caller). With no
    ``subject`` the door deposits that it resolved none, so an async park is not subject-indexed.
    """
    return state_context(api_state_context_value(door, subject, actor))


@contextmanager
def live_door_scope(door: str, subject: StateSubject | None, *, attribute: bool) -> Iterator[None]:
    """The scope a live door runs its caller's tool or agent in, under the identity its door bound.

    When ``attribute`` and an identity is bound, its key (or account) as the run's attribution,
    so the run's trace is tagged with it; then the subject
    context under ``door`` with the acting principal as ``actor`` (:func:`api_state_context`).
    """
    from tai42_contract.monitoring import RunAttribution

    from tai42_skeleton.access_control.user import request_identity
    from tai42_skeleton.tools.attribution import run_attribution

    caller_key, _restricted = request_identity()
    attribution = (
        run_attribution(RunAttribution(user_id=caller_key)) if attribute and caller_key is not None else nullcontext()
    )
    with attribution, api_state_context(door, subject, acting_principal()):
        yield


def unencodable_outcome(tool_name: str, outcome: Any) -> ToolResultEncodingError | None:
    """The refusal for a failed ``outcome`` holding a lone UTF-16 surrogate or nested too deep, else ``None``.

    A surrogate passes ``json.dumps`` but breaks the utf-8 wire encode; too deep is past the deepest
    answer, which an outcome that holds itself always is. The contract promises the rest: an outcome is
    a plain JSON mapping. The refusal names the tool and the offending JSON path, and the finding is
    logged at WARNING. Each door raises it through its own error.
    """
    offending_path = find_unencodable_place(outcome)
    if offending_path is None:
        return None
    logger.warning("tool %r failed with an outcome that cannot be JSON-encoded at %s", tool_name, offending_path)
    return ToolResultEncodingError(tool_name, offending_path)
