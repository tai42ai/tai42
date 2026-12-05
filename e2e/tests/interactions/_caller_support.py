"""Shared drivers for the caller-ask e2e suites: the subject shape a parking run and its resumer address, and the
single caller ask parked on a subject."""

from __future__ import annotations

from typing import Any

from tai42_e2e import wait_for_async
from tai42_e2e.tool_runs import await_result, submit


def person_subject(key: str) -> dict[str, str]:
    """A ``person``-kind subject scope both a parking run and its resumer address."""
    return {"target_kind": "tool", "target_name": "held_run", "kind": "person", "key": key}


async def caller_ask_id(api: Any, subj: dict[str, str], *, deadline: float = 15.0) -> str:
    """Submit ``caller_list`` on ``subj`` and return the id of the single caller ask parked there."""

    async def _one() -> str | None:
        run_id = await submit(api, "caller_list", {}, subj)
        entries = await await_result(api, run_id)
        return entries[0]["id"] if len(entries) == 1 else None

    return await wait_for_async(_one, deadline=deadline, message="a single caller ask never appeared on the subject")
