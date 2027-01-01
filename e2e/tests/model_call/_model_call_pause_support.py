"""What the pause sets of the model call share: the scripted ask, a paused call's question and its rows, the run's
subject and the outcome waiting on it, a later call that waits for its thread, and the pause index as the harness
reads it and holds a drive of it.

A bare-name sibling module (the suite's convention).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

from redis.asyncio import Redis
from tai42_kit.interactions.park_index import ParkIndex
from tai42_skeleton.operations.model_call.pause.index import PAUSE_NAMESPACE
from tai42_skeleton.operations.model_call.pause.thread_wait import LATER_CALL_CAUSE
from tai42_skeleton.settings.model_call import ModelCallRedisSettings

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.pending_asks import pending_items
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.runs_index import listed
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_result
from tai42_e2e_waiting import wait_absent_async, wait_for_async

from ._model_call_support import called

#: The probe tool that asks asynchronously.
ASK = "e2e_model_call_async_ask"

#: The probe tool that holds its call until the harness releases it.
HOLD = "e2e_hold_until_released"

#: The result a question withdrawn by a later call on its thread leaves.
WITHDRAWN = f"withdrawn: {LATER_CALL_CAUSE}"


def asking(question: str, *, on_expiry: str = "kill", expiry_seconds: float = 3600) -> dict[str, Any]:
    """The scripted turn that calls the asking tool."""
    return {"tool_call": asking_call(question, on_expiry=on_expiry, expiry_seconds=expiry_seconds)}


def asking_call(question: str, *, on_expiry: str = "kill", expiry_seconds: float = 3600) -> dict[str, Any]:
    """The scripted call of the asking tool, for a turn that makes several."""
    return {
        "name": ASK,
        "arguments": {"question": question, "expiry_seconds": expiry_seconds, "on_expiry": on_expiry},
    }


def holding(key: str) -> dict[str, Any]:
    """The scripted turn that calls the holding tool on ``key``."""
    return {"tool_call": {"name": HOLD, "arguments": {"key": key}}}


async def held(stack: TaiStack, key: str) -> None:
    """Return once the holding tool holds on ``key``."""
    await wait_decoded_records(stack, key, deadline=SESSION_DEADLINE, message=f"nothing held on {key}")


def paused_on(body: dict[str, Any]) -> str:
    """The interaction id a paused call's answer names."""
    assert "answer" not in body, body
    return body["pause"]["suspended"]["interaction_id"]


async def waiting_call(api: ApiClient, body: dict[str, Any]) -> asyncio.Task[dict[str, Any]]:
    """A call of ``body`` under way, still waiting after two reads of its held thread, one each second."""
    call = asyncio.create_task(called(api, body))

    async def returned() -> bool:
        return call.done()

    await wait_absent_async(returned, window=2, message="the call returned while its thread was held")
    return call


async def ended_rows(api: ApiClient, interaction_id: str, door: str) -> list[dict[str, Any]]:
    """Every ended row of the park lifecycle ``interaction_id`` on ``door``, newest first."""
    return [row for row in await listed(api, interaction=interaction_id) if row["door"] == door and row.get("endedAt")]


async def rows_once(api: ApiClient, interaction_id: str, door: str, outcome: str) -> list[dict[str, Any]]:
    """The ended rows of the park lifecycle ``interaction_id`` on ``door``, once one of them has ``outcome``."""

    async def ended() -> list[dict[str, Any]] | None:
        rows = await ended_rows(api, interaction_id, door)
        return rows if any(row["outcome"] == outcome for row in rows) else None

    return await wait_for_async(
        ended, deadline=SESSION_DEADLINE, message=f"no {outcome} row of {interaction_id} on {door}"
    )


async def row_with(api: ApiClient, interaction_id: str, door: str) -> dict[str, Any]:
    """The ended row of the park lifecycle ``interaction_id`` on ``door``."""

    async def ended() -> dict[str, Any] | None:
        rows = await ended_rows(api, interaction_id, door)
        return rows[0] if rows else None

    return await wait_for_async(ended, deadline=SESSION_DEADLINE, message=f"no ended row of {interaction_id} on {door}")


async def pending_with(api: ApiClient, question: str) -> dict[str, Any]:
    """The pending item of ``api``'s caller that carries ``question``, once it is listed."""

    async def found() -> dict[str, Any] | None:
        items = [item for item in await pending_items(api) if question in json.dumps(item)]
        return items[0] if items else None

    return await wait_for_async(found, deadline=SESSION_DEADLINE, message=f"{question!r} was never pending")


async def answer(api: ApiClient, interaction_id: str, text: str) -> None:
    """Answer ``interaction_id`` with ``text`` on the answer door."""
    answered = await api.post(f"/api/interactions/{interaction_id}/answer", json={"answer": text})
    assert answered["status"] == "answered", answered


def run_subject(key: str) -> dict[str, str]:
    """A subject a model call is started on and its outcome taken from."""
    return {"target_kind": "tool", "target_name": "model_call", "kind": "person", "key": key}


async def ran_on(stack: TaiStack, subject: dict[str, str], tool: str, arguments: dict[str, Any]) -> Any:
    """The result of ``tool`` run on ``subject`` through the tools door, which admits an administrator alone."""
    return await run_result(stack.api(), tool, arguments, subject)


async def entries_on(stack: TaiStack, subject: dict[str, str]) -> list[dict[str, Any]]:
    """The entries parked on ``subject``: its open asks and its waiting outcomes."""
    return await ran_on(stack, subject, "list_parked", {})


async def outcome_on(stack: TaiStack, subject: dict[str, str], status: str) -> dict[str, Any]:
    """The one outcome of ``status`` waiting on ``subject``, once it waits."""

    async def waiting() -> dict[str, Any] | None:
        entries = [entry for entry in await entries_on(stack, subject) if entry["status"] == status]
        return entries[0] if entries else None

    return await wait_for_async(waiting, deadline=SESSION_DEADLINE, message=f"no {status} outcome on {subject}")


async def taken_from(stack: TaiStack, subject: dict[str, str]) -> Any:
    """The finished outcome waiting on ``subject``, taken from it once it waits."""
    entry = await outcome_on(stack, subject, "finished")
    taken = await ran_on(stack, subject, "resume_parked", {"interaction_id": entry["id"]})
    assert taken["action"] == "taken", taken
    return taken["result"]


@contextlib.asynccontextmanager
async def stack_pause_index(stack: TaiStack) -> AsyncIterator[ParkIndex]:
    """The stack's pause index, read by the harness on the stack's Redis."""
    url = stack.resources.redis_url
    async with Redis.from_url(url, decode_responses=True) as client:

        @contextlib.asynccontextmanager
        async def connected() -> AsyncIterator[Redis]:
            yield client

        yield ParkIndex(PAUSE_NAMESPACE, ModelCallRedisSettings(redis_url=url), client=connected)


@contextlib.asynccontextmanager
async def held_drive(stack: TaiStack, interaction_id: str) -> AsyncIterator[None]:
    """Hold the drive lease of the step ``interaction_id`` paused, once it is indexed, as its driving worker does."""
    async with stack_pause_index(stack) as index:
        entry = await wait_for_async(
            lambda: index.read_entry(interaction_id),
            deadline=SESSION_DEADLINE,
            message=f"the pause of {interaction_id} was never indexed",
        )
        async with index.claim(entry["thread_key"], entry["superstep_id"]):
            yield


async def step_ended(stack: TaiStack, thread_key: str) -> None:
    """Return once the pause index names no step of ``thread_key``."""
    async with stack_pause_index(stack) as index:

        async def none_live() -> bool:
            return not await index.live_steps(thread_key)

        await wait_for_async(none_live, deadline=SESSION_DEADLINE, message=f"a step of {thread_key} never ended")


__all__ = [
    "ASK",
    "HOLD",
    "WITHDRAWN",
    "answer",
    "asking",
    "asking_call",
    "entries_on",
    "held",
    "held_drive",
    "holding",
    "outcome_on",
    "paused_on",
    "pending_with",
    "ran_on",
    "row_with",
    "rows_once",
    "run_subject",
    "stack_pause_index",
    "step_ended",
    "taken_from",
    "waiting_call",
]
