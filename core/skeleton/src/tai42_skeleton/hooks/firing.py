"""How a hook fires: whether its owner reads the event's record, the identity and use check, and its tool's start."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from tai42_contract.hooks.models import HookParams
from tai42_contract.monitoring import SpanKind
from tai42_contract.ownership import OwnershipAct
from tai42_contract.retry import RetryLevel
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.hooks.runs.models import OwnedRecordName
from tai42_skeleton.monitoring import get_monitoring
from tai42_skeleton.operations.record_reach import principal_names_in_reach
from tai42_skeleton.ownership.check import check_act


async def owner_reads_record(hook: HookParams, about: OwnedRecordName) -> bool:
    """Whether the hook's owner reads the record the event is about."""
    with get_monitoring().writer.start_span(name="hook_check_reader", kind=SpanKind.CHAIN):
        return bool(await principal_names_in_reach(hook.owner, about.kind, (about.name,)))


@asynccontextmanager
async def hook_fire_scope(hook: HookParams, door: str) -> AsyncIterator[None]:
    """Run the ``async with`` body — one fire of ``hook`` under ``door`` — as the hook's ``runs_as`` key.

    The key must be one of the hook's owner's, and the fire is a use of the hook: a disabled
    hook is refused ``hook <name> is disabled`` before the body. The body is the whole fire,
    its condition first: everything it renders renders as the hook's key.
    """
    async with bind_execution_identity(
        hook.runs_as, bound_fingerprint=hook.runs_as_fingerprint, door=door, owner=hook.owner
    ):
        await check_act(hook, OwnershipAct.USE, name=hook.name)
        yield


def recorded_start(
    tool: str,
    tool_input: dict[str, Any],
    run_recorded: Callable[..., Awaitable[None]],
    idempotency_key: str,
    *,
    retry: RetryLevel,
) -> Callable[[Mapping[str, Any]], Awaitable[None]]:
    """The ``visit`` start callable of a hook run: run ``tool`` recorded, keyed by the run's idempotency key.

    The ``extras`` ``visit`` hands the callable reach the started run through ``run_recorded``,
    which threads them to the target's dispatch. The idempotency key is merged last, so a door's
    ``extras_expr`` cannot overwrite it. ``retry`` is the hook's choice, which the tool's call is made at.
    """

    async def _start(extras: Mapping[str, Any]) -> None:
        await run_recorded(
            tool,
            tool_input,
            extras={**extras, TOOL_EXTRA_IDEMPOTENCY_KEY: idempotency_key},
            retry=retry,
        )

    return _start


__all__ = ["hook_fire_scope", "owner_reads_record", "recorded_start"]
