"""The files a schedule and a hook hand an agent, on the fake kind: converted by the lines of the agent's template in
the session's turn, the record itself converting nothing.

A file named at every fire is converted at the first and found at the next. An event's media id is a file once the
hook's program lifts it into the attachments, and a text where it stays in the event's text. A conversion that fails
stands on the file, and the fire is answered.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tai42_e2e.content_samples import locked_pdf
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import turn_reply
from tai42_e2e.session_rows import record_opened_rows
from tai42_e2e.session_setup import close, opened, person, person_key, template
from tai42_e2e.session_store import stored_events_named
from tai42_e2e.stack import TaiStack

from ..media_formats._media_formats_support import PDF  # noqa: TID252 the media formats' own names
from ._conversions_support import (
    READER,
    converting_template,
    ended_conversions,
    listed_conversions,
    notes_alone,
    notes_with_text,
    reply_over_files,
    uploaded_notes,
)

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "setting:agent-kind:e2e-fake-kind",
    "setting:router:media_formats",
    "setting:tool:document_link_to_text",
)

#: A whole-second schedule interval: a scheduler re-arms on integer seconds.
_SCHEDULE_INTERVAL_SECONDS = 2

# The event's text, and the file the event names where it names one.
_LIFTS_THE_FILE = "{text: .note, attachments: [.file // empty]}"


def _slug(uniq: Callable[[str], str], prefix: str) -> str:
    return uniq(prefix).replace("_", "-")


@asynccontextmanager
async def _scheduled_session(
    api: ApiClient, key: SeededKey, uniq: Callable[[str], str], agent: str, media_id: str
) -> AsyncIterator[str]:
    """The session a recurring schedule at ``agent``, its stored input naming the file, fires into while the body
    runs."""
    name = _slug(uniq, "file-schedule")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "agent",
            "target_name": agent,
            "input": {"text": "tick", "attachments": [media_id]},
            "cadence": {"kind": "interval", "every": _SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": key.key_id,
        },
    )
    try:
        (row,) = await record_opened_rows(api, "schedule", name)
        yield str(row["id"])
    finally:
        await api.delete(f"/api/schedules/{name}")


# A fire on a backend whose job loop is not the serving loop takes no hold, so the walk starts the turn: fast here.
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process")
async def test_a_schedule_s_file_is_converted_at_the_first_fire_and_found_at_the_second(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_takeover_stack, uniq)
    api = key.api(sessions_takeover_stack.base_url())
    agent = await converting_template(api, uniq)

    async with _scheduled_session(api, key, uniq, agent, await uploaded_notes(api)) as session_id:
        for turn in (1, 2):
            assert await turn_reply(api, session_id, count=turn) == f"echo: tick {notes_with_text(turn)}"
        assert b"Quarterly notes" in await session_file(api, session_id, ".inbox/2/notes.txt")
        runs = await ended_conversions(api)

    assert [(run["tool"], run["outcome"]) for run in runs] == [(READER, "success")]
    await close(api, session_id)


# A fire on a backend whose job loop is not the serving loop takes no hold, so the walk starts the turn: fast here.
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "store:postgres")
async def test_a_conversion_that_fails_does_not_fail_the_schedule_s_fire(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_takeover_stack, uniq)
    api = key.api(sessions_takeover_stack.base_url())
    agent = await converting_template(api, uniq)
    locked = await uploaded_media(api, "locked.pdf", PDF, locked_pdf())

    async with _scheduled_session(api, key, uniq, agent, locked) as session_id:
        for turn in (1, 2):
            reply = await turn_reply(api, session_id, count=turn)
            assert reply.startswith(f"echo: tick [.inbox/{turn}/locked.pdf application/pdf not converted: "), reply
        assert stored_events_named(sessions_takeover_stack, session_id, "error") == []
        # A failure is no result, so each fire runs the tool again.
        runs = await ended_conversions(api, 2)

    assert {(run["tool"], run["outcome"]) for run in runs if run.get("endedAt")} == {(READER, "error")}
    await close(api, session_id)


async def _fire(stack: TaiStack, topic: str, payload: dict[str, Any]) -> None:
    fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json=payload)
    assert fired.status_code == 200, fired.text


async def test_a_hook_s_program_lifts_the_event_s_file_and_an_id_left_in_the_text_converts_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_stack, uniq)
    api = key.api(sessions_stack.base_url())
    notes = await uploaded_notes(api)
    # A program claims nothing: the file it adds must be one a record already holds, here this session's input.
    holding = await opened(api, await template(api, uniq))
    assert await reply_over_files(api, holding, "keep", notes) == f"echo: keep {notes_alone(1)}"
    agent, hook = await converting_template(api, uniq), _slug(uniq, "file-hook")
    await api.post(
        "/api/hooks",
        json={
            "name": hook,
            "topic": hook,
            "target_kind": "agent",
            "target_name": agent,
            "runs_as": key.key_id,
            "start_expr": {"content": _LIFTS_THE_FILE},
        },
    )

    await _fire(sessions_stack, hook, {"note": notes})
    (row,) = await record_opened_rows(api, "hook", hook)
    assert await turn_reply(api, row["id"], count=1) == f"echo: {notes}"
    assert await listed_conversions(api) == []

    await _fire(sessions_stack, hook, {"note": "read", "file": notes})
    assert await turn_reply(api, row["id"], count=2) == f"echo: read {notes_with_text(2)}"
    assert b"Quarterly notes" in await session_file(api, row["id"], ".inbox/2/notes.txt")
    assert [(run["tool"], run["outcome"]) for run in await ended_conversions(api)] == [(READER, "success")]
    for session_id in (holding, row["id"]):
        await close(api, session_id)


async def _run_once_reply(api: ApiClient, agent: str) -> str:
    """What ``agent`` answers to a run set for once that names a file uploaded for it alone."""
    fired = await api.post(
        "/api/schedules",
        json={
            "target_kind": "agent",
            "target_name": agent,
            "input": {"text": "once", "attachments": [await uploaded_notes(api)]},
        },
    )
    reply = await turn_reply(api, fired["session_id"])
    await close(api, fired["session_id"])
    return reply


async def test_a_run_set_for_once_has_the_file_uploaded_for_it_converted(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    assert await _run_once_reply(api, await converting_template(api, uniq)) == f"echo: once {notes_with_text(1)}"
    assert [(run["tool"], run["outcome"]) for run in await ended_conversions(api)] == [(READER, "success")]


async def test_an_agent_whose_template_has_no_line_gets_the_file_alone(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    assert await _run_once_reply(api, await template(api, uniq)) == f"echo: once {notes_alone(1)}"
    assert await listed_conversions(api) == []
