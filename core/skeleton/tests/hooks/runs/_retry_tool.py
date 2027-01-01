"""A tool whose first calls fail before they begin, for the hook-run tests that start it through the real dispatch.

``calls`` records each body invocation; a test clears it before firing.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.tools import FailureState, note_failure_state

calls: list[int] = []


@tai42_app.tools.tool
async def retried_probe(fail_times: int) -> dict:
    """Fail the first ``fail_times`` invocations as never reached, then answer."""
    calls.append(fail_times)
    if len(calls) <= fail_times:
        note_failure_state(FailureState.NEVER_REACHED)
        raise ConnectionError("upstream down")
    return {"attempts": len(calls)}
