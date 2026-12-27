"""What every schedule create shares, whatever its target: its derived name, its key's fingerprint, its failures."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.backend import SCHEDULE_KIND, ScheduleCadence
from tai42_contract.errors import OperationError
from tai42_kit.backend.schedule_fire import ScheduleExpressionError
from tai42_kit.utils.data import text_to_md5

from tai42_skeleton.operations import BadRequestError, OperationFailedError
from tai42_skeleton.operations._authority import assert_runs_as_bindable
from tai42_skeleton.operations.reference_check import RegistryReference, reference_refusal
from tai42_skeleton.ownership import creating_owner
from tai42_skeleton.tools.binding import UnknownToolError
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

logger = logging.getLogger(__name__)


def derived_schedule_name(target_name: str, members: dict[str, Any], cadence: ScheduleCadence) -> str:
    """A deterministic name when the caller gives none: the target plus a fingerprint of the full schedule spec.

    The spec fingerprint covers ``members`` (the target and what its fires carry) and the cadence. An identical
    re-add resolves to the same name and updates that schedule in place; any change of what it fires or of its
    cadence yields a distinct name, so repeated adds never clobber a different schedule.
    """
    spec = json.dumps(
        {**members, "cadence": cadence.model_dump(mode="json")},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return f"{target_name}_{text_to_md5(spec)[:12]}"


async def dispatch_schedule_creation(dispatch_name: str, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``coro_factory`` (the recurring schedule submit or the run-once fire), mapping its failures.

    The unknown target vanishing between lookup and dispatch is a 400, and so are arguments the target
    refuses before it runs, and an expression of the schedule that fails, with its own words; a typed
    operation error is the inner tool's own answer and propagates; any other raise, an expression that
    fails inside the tool's run included, is a wrapped creation failure.
    """
    try:
        return await coro_factory()
    except UnknownToolError as exc:
        if exc.tool_name == dispatch_name:
            raise BadRequestError(reference_refusal([RegistryReference("scheduled tool", dispatch_name)])) from exc
        logger.exception("create-schedule %r raised unknown-tool %r during execution", dispatch_name, exc.tool_name)
        raise OperationFailedError(f"schedule creation failed (unknown tool {exc.tool_name})") from exc
    except OperationError:
        raise
    except ScheduleExpressionError as exc:
        raise BadRequestError(f"invalid schedule: {exc}") from exc
    except Exception as exc:
        if isinstance(exc, ToolArgumentsRefusedError) and exc.tool_name == dispatch_name:
            raise BadRequestError(str(exc)) from exc
        logger.exception("create-schedule %r raised during execution", dispatch_name)
        raise OperationFailedError(f"schedule creation failed ({type(exc).__name__})") from exc


async def creator_fingerprint(caller: Any, runs_as: str | None) -> str | None:
    """The fingerprint of ``runs_as``, a key of the create's owner, under the write rule; ``None`` for no key."""
    owner = creating_owner(SCHEDULE_KIND)
    return await assert_runs_as_bindable(caller, SCHEDULE_KIND.noun.one, runs_as, owner=owner)


__all__ = ["creator_fingerprint", "derived_schedule_name", "dispatch_schedule_creation"]
