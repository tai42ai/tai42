"""A tool whose first calls fail before they begin, for the run-index tests of a call made again.

In its own module, so no module is imported by two manifest sections. ``calls`` records each body invocation.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.tools import FailureState, note_failure_state

calls: list[str] = []


@tai42_app.tools.tool
async def flaky_fetch(city: str, fail_times: int = 1) -> dict:
    """Fail the first ``fail_times`` invocations as never reached, then answer."""
    calls.append(city)
    if len(calls) <= fail_times:
        note_failure_state(FailureState.NEVER_REACHED)
        raise ConnectionError("upstream down")
    return {"city": city, "attempts": len(calls)}
