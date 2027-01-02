"""What every schedule create shares, whatever its target: its derived name, its key's fingerprint, its failures."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.backend import SCHEDULE_KIND, ScheduleCadence
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.states import StateBinding, StateSubject
from tai42_kit.backend.schedule_fire import ScheduleExpressionError
from tai42_kit.utils.data import text_to_md5
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_SUBJECT_ARG,
)

from tai42_skeleton.operations._authority import assert_runs_as_bindable
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.reference_check import RegistryReference, reference_refusal
from tai42_skeleton.ownership.standing import creating_owner
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError, typed_answer

logger = logging.getLogger(__name__)


def derived_schedule_name(
    target_name: str,
    members: dict[str, Any],
    cadence: ScheduleCadence,
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
) -> str:
    """A deterministic name when the caller gives none: the target plus a fingerprint of the full schedule spec.

    The spec fingerprint covers ``members`` (the target and the arguments or input its fires carry), the
    subject, the binding, the expressions of the contract and the cadence. The key it runs as and its
    retry choice are no part of what it fires: a re-add with another is an edit of the same schedule. An
    identical re-add resolves to the same name and updates that schedule in place; any change of what it
    fires or of its cadence yields a distinct name, so repeated adds never clobber a different schedule.
    """
    spec = json.dumps(
        {
            **members,
            "cadence": cadence.model_dump(mode="json"),
            "subject": None if subject is None else subject.model_dump(mode="json"),
            "state_binding": None if state_binding is None else state_binding.model_dump(mode="json"),
            "contract": None if contract is None else contract.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return f"{target_name}_{text_to_md5(spec)[:12]}"


def recurring_door_stamps(
    *,
    subject: StateSubject | None,
    runs_as: str | None,
    fingerprint: str | None,
    contract: ParkableDoorMixin | None,
) -> dict[str, Any]:
    """The reserved stamps every recurring fire pops, whatever its target, from the door's validated fields."""
    stamps: dict[str, Any] = {}
    if subject is not None:
        stamps[SCHEDULE_SUBJECT_ARG] = subject.model_dump(mode="json")
    if runs_as is not None:
        stamps[SCHEDULE_RUNS_AS_ARG] = runs_as
        stamps[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] = fingerprint
    if contract is not None:
        stamps[SCHEDULE_CONTRACT_ARG] = contract.model_dump(mode="json")
    return stamps


async def dispatch_schedule_creation(dispatch_name: str, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``coro_factory`` (the recurring schedule submit or the run-once fire), mapping its failures.

    The unknown target vanishing between lookup and dispatch is a 400, and so are arguments the target
    refuses before it runs, and an expression of the schedule that fails, with its own words; a typed
    operation error is the inner tool's own answer and propagates, one a tool error was raised from
    or answers by its kind included; any other raise, an expression that fails inside the tool's run
    included, is a wrapped creation failure.
    """
    try:
        return await coro_factory()
    except ScheduleExpressionError as exc:
        raise BadRequestError(f"invalid schedule: {exc}") from exc
    except Exception as exc:
        if isinstance(exc, UnknownToolError) and exc.tool_name == dispatch_name:
            raise BadRequestError(reference_refusal([RegistryReference("scheduled tool", dispatch_name)])) from exc
        answer = typed_answer(exc)
        if answer is not None:
            raise answer  # noqa: B904 - ``from`` would overwrite the cause the tool's own error carries
        if isinstance(exc, UnknownToolError):
            logger.exception("create-schedule %r raised unknown-tool %r during execution", dispatch_name, exc.tool_name)
            raise OperationFailedError(f"schedule creation failed (unknown tool {exc.tool_name})") from exc
        if isinstance(exc, ToolArgumentsRefusedError) and exc.tool_name == dispatch_name:
            raise BadRequestError(str(exc)) from exc
        logger.exception("create-schedule %r raised during execution", dispatch_name)
        raise OperationFailedError(f"schedule creation failed ({type(exc).__name__})") from exc


async def creator_fingerprint(caller: Any, runs_as: str | None) -> str | None:
    """The fingerprint of ``runs_as``, a key of the create's owner, under the write rule; ``None`` for no key."""
    owner = creating_owner(SCHEDULE_KIND)
    return await assert_runs_as_bindable(caller, SCHEDULE_KIND.noun.one, runs_as, owner=owner)


__all__ = ["creator_fingerprint", "derived_schedule_name", "dispatch_schedule_creation", "recurring_door_stamps"]
