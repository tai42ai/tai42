"""The recording of a nested tool call on the row of the run it is part of, around its whole ``run_tool``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.tools import collect_nested_dispatch_usage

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
from tai42_skeleton.runs.recorded_values import failure_text
from tai42_skeleton.tools.dispatch_scope import collecting_call_attempts, recorded_by_its_caller
from tai42_skeleton.tools.door_run import outermost_run
from tai42_skeleton.tools.run_value import ToolResultEncodingError, tool_return_value
from tai42_skeleton.tools.secret_reveal import secret_was_revealed
from tai42_skeleton.tools.turn_budget import spent_budget_error


def _run_value(key: str, result: Any, *, reduced: bool) -> Any:
    """``key``'s ``result`` as the value ``run_tool`` makes of it: itself where ``reduced``, else its door's form."""
    if secret_was_revealed():
        return SECRET_PLACEHOLDER
    if reduced:
        return result
    try:
        return tool_return_value(key, result)
    except ToolResultEncodingError:
        return result


async def recording_a_nested_call(
    key: str, arguments: dict[str, Any], dispatch: Callable[[], Awaitable[Any]], *, reduced: bool
) -> Any:
    """Run ``dispatch``, the whole dispatch of ``key``, and add its entry to its run's nested calls as it ends.

    The outermost dispatch is the run's row itself, a call its caller records has its entry there, and a run no row
    records collects none: each is run as it is. An entry is added however the dispatch ends, a refusal before the
    tool ran and a cancel among them; one the turn's spent budget ended holds the error the turn's caller gets. Its
    name is written as a failure's text is stored, for a call may name no tool there is.
    ``reduced`` is whether ``dispatch`` answers the run's value itself rather than its door's form of it.
    """
    with taking_engine_call_id() as call_id:
        entries = open_nested_calls()
        if entries is None or outermost_run() or recorded_by_its_caller():
            return await dispatch()
        digest = recorded_digest(key, arguments)
        outcome: dict[str, Any] = {}
        with (
            collecting_call_attempts() as attempts,
            noting_call_connection() as used,
            collect_nested_dispatch_usage() as usage,
        ):
            try:
                result = await dispatch()
            except BaseException as exc:
                outcome = recorded_error(spent_budget_error(exc) or exc)
                raise
            else:
                outcome = recorded_result(key, result, lambda answered: _run_value(key, answered, reduced=reduced))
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
