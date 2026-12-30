"""The recording of a nested tool call on the row of the run it is part of, around its whole ``run_tool``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from tai42_contract.tools import collect_nested_dispatch_usage
from tai42_kit.utils.error_text import failure_text

from tai42_skeleton.runs.chokepoint import summed_usage
from tai42_skeleton.runs.connections_used import noting_call_connection
from tai42_skeleton.runs.nested_calls import (
    nested_call_entry,
    open_nested_calls,
    recorded_digest,
    recorded_error,
    recorded_result,
    taking_engine_call_id,
)
from tai42_skeleton.tools.dispatch_scope import collecting_call_attempts, recorded_by_its_caller
from tai42_skeleton.tools.door_run import outermost_run
from tai42_skeleton.tools.turn_budget import spent_budget_error


async def recording_a_nested_call(
    key: str, recorded: Callable[[], Awaitable[Mapping[str, Any]]], dispatch: Callable[[], Awaitable[Any]]
) -> Any:
    """Run ``dispatch``, the whole dispatch of ``key``, and add its entry to its run's nested calls as it ends.

    The outermost dispatch is the run's row itself, a call its caller records has its entry there, and a run no row
    records collects none: each is run as it is. An entry is added however the dispatch ends, a refusal before the
    tool ran and a cancel among them; one the turn's spent budget ended holds the error the turn's caller gets. Its
    digest is of the arguments ``recorded`` answers, the call's as its records hold them. Its name is written as a
    failure's text is stored, for a call may name no tool there is.
    """
    with taking_engine_call_id() as call_id:
        entries = open_nested_calls()
        if entries is None or outermost_run() or recorded_by_its_caller():
            return await dispatch()
        digest: str | None = None
        outcome: dict[str, Any] = {}
        with (
            collecting_call_attempts() as attempts,
            noting_call_connection() as used,
            collect_nested_dispatch_usage() as usage,
        ):
            try:
                digest = recorded_digest(key, await recorded())
                result = await dispatch()
            except BaseException as exc:
                outcome = recorded_error(spent_budget_error(exc) or exc)
                raise
            else:
                outcome = recorded_result(key, result)
                return result
            finally:
                entries.append(
                    nested_call_entry(
                        call_id=call_id,
                        name=failure_text(key),
                        arguments_digest=digest,
                        outcome=outcome,
                        attempts=attempts,
                        cost_usd=summed_usage(usage).cost_usd,
                        connection=used.record,
                    )
                )


__all__ = ["recording_a_nested_call"]
