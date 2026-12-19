"""The recording of a nested tool call on the row of the run it is part of, around its whole ``run_tool``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

from tai42_contract.monitoring import TokenUsage
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.tools import collect_dispatch_usage, report_dispatch_usage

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
from tai42_skeleton.tools.reveal_gate import secret_was_revealed
from tai42_skeleton.tools.run_value import ToolResultEncodingError, tool_return_value


@contextmanager
def _usage_of_the_call() -> Iterator[list[TokenUsage]]:
    """Collect the usage the body reports, then report it to the dispatch around it, however the body ends."""
    usage: list[TokenUsage] = []
    try:
        with collect_dispatch_usage() as usage:
            yield usage
    finally:
        for reported in usage:
            report_dispatch_usage(reported)


def _run_value(key: str, result: Any) -> Any:
    """``key``'s ``result``, in whichever form its door's call answers it, as the value ``run_tool`` makes of it."""
    if secret_was_revealed():
        return SECRET_PLACEHOLDER
    try:
        return tool_return_value(key, result)
    except ToolResultEncodingError:
        return result


async def recording_a_nested_call(key: str, arguments: dict[str, Any], dispatch: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``dispatch``, the whole dispatch of ``key``, and add its entry to its run's nested calls as it ends.

    The outermost dispatch is the run's row itself, a call its caller records has its entry there, and a run no row
    records collects none: each is run as it is. An entry is added however the dispatch ends, a refusal before the
    tool ran and a cancel among them.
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
            _usage_of_the_call() as usage,
        ):
            try:
                result = await dispatch()
            except BaseException as exc:
                outcome = recorded_error(key, exc)
                raise
            else:
                outcome = recorded_result(key, result, lambda answered: _run_value(key, answered))
                return result
            finally:
                entries.append(
                    nested_call_entry(
                        call_id=call_id,
                        name=key,
                        arguments_digest=digest,
                        outcome=outcome,
                        attempts=attempts,
                        cost_usd=summed_usage(usage).cost_usd,
                        connection=used.record,
                    )
                )


__all__ = ["recording_a_nested_call"]
