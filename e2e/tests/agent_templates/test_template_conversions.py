"""An agent template's conversions in its sessions, on the fake kind: a file handed to a session stands in its inbox
with its result beside it, or with why it has none, and the turn answers either way.

The lines are the version's: an open session keeps those it was opened with. They are set alone, by the route and by
the command, each a new version. Stop ends a conversion with its turn.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.content_samples import locked_pdf, locked_pdf_message
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.feature_env import PUBLIC_BASE_URL
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.probe_records import first_record
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_setup import close, opened, person, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, run_tai
from tai42_e2e_kinds.names import FAKE_KIND

from ..media_formats._media_formats_support import OWN, PDF, TEXT, declare  # noqa: TID252 the media formats' own doors
from ._conversions_support import (
    PDF_TO_TEXT,
    READER,
    converting_template,
    ended_conversions,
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


async def test_a_pdf_stands_in_the_inbox_with_its_text_beside_it_and_a_later_turn_runs_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await converting_template(api, uniq))
    notes = await uploaded_notes(api)

    assert await reply_over_files(api, session_id, "read", notes) == f"echo: read {notes_with_text(1)}"
    assert b"Quarterly notes" in await session_file(api, session_id, ".inbox/1/notes.txt")
    assert (await session_file(api, session_id, ".inbox/1/notes.pdf")).startswith(b"%PDF")

    assert await reply_over_files(api, session_id, "again", notes, turn=2) == f"echo: again {notes_with_text(2)}"
    assert b"Quarterly notes" in await session_file(api, session_id, ".inbox/2/notes.txt")
    assert [(row["tool"], row["outcome"]) for row in await ended_conversions(api)] == [(READER, "success")]
    await close(api, session_id)


async def test_a_locked_pdf_gives_the_turn_its_answer_the_error_on_the_file_and_the_failed_run_in_runs(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await converting_template(api, uniq))
    locked = await uploaded_media(api, "locked.pdf", PDF, locked_pdf())

    reply = await reply_over_files(api, session_id, "read", locked)

    error = locked_pdf_message(f"{PUBLIC_BASE_URL}/api/interactions/media/{locked}")
    assert reply.startswith("echo: read [.inbox/1/locked.pdf application/pdf not converted: ")
    assert error in reply
    (run,) = await ended_conversions(api)
    assert (run["tool"], run["outcome"]) == (READER, "error")
    assert error in run["error"]
    assert await events_named(api, session_id, "error") == []
    await close(api, session_id)


async def _link_opening_preset(api: ApiClient, uniq: Callable[[str], str]) -> str:
    """The caller's preset that requests the link it is given over HTTP, as an outside tool does, and answers the text
    it got; its name."""
    name = uniq("link-opener")
    body = {
        "name": name,
        "base_tool": "e2e_http_probe",
        "description": "the text at a link",
        "output_map": ".body_head",
    }
    await api.post("/api/presets", json=body)
    return name


@pytest.mark.needs("setting:TAI_PUBLIC_BASE_URL=unset", "probe-tools")
async def test_without_a_public_address_the_platform_s_reader_converts_and_an_outside_tool_fails(
    sessions_without_public_address_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_without_public_address_stack, uniq)
    session_id = await opened(api, await converting_template(api, uniq))
    assert (
        await reply_over_files(api, session_id, "read", await uploaded_notes(api)) == f"echo: read {notes_with_text(1)}"
    )
    assert b"Quarterly notes" in await session_file(api, session_id, ".inbox/1/notes.txt")
    await close(api, session_id)

    other = person(sessions_without_public_address_stack, uniq)
    preset = await _link_opening_preset(other, uniq)
    await declare(other, OWN, preset, PDF)
    session_id = await opened(other, await converting_template(other, uniq))
    reply = await reply_over_files(other, session_id, "read", await uploaded_notes(other))

    error = "Request URL is missing an 'http://' or 'https://' protocol."
    assert reply.startswith("echo: read [.inbox/1/notes.pdf application/pdf not converted: ")
    assert error in reply
    (run,) = await ended_conversions(other)
    assert (run["preset"], run["outcome"]) == (preset, "error")
    assert error in run["error"]
    await close(other, session_id)


async def test_a_version_saved_with_new_lines_leaves_an_open_session_as_it_was(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    before = await opened(api, agent)
    body = {"kind": FAKE_KIND, "instructions": "Answer in one line.", "conversions": [PDF_TO_TEXT]}
    saved = await api.post(f"/api/agents/{agent}/versions", json=body)
    assert (saved["version"], saved["conversions"]) == (2, [PDF_TO_TEXT])
    after = await opened(api, agent)
    notes = await uploaded_notes(api)

    assert await reply_over_files(api, before, "read", notes) == f"echo: read {notes_alone(1)}"
    assert await reply_over_files(api, after, "read", notes) == f"echo: read {notes_with_text(1)}"
    for session_id in (before, after):
        await close(api, session_id)


@pytest.mark.needs("kind:storage", "cli")
async def test_a_template_s_lines_are_set_by_the_route_and_the_command_each_a_version_with_its_folder_unchanged(
    agent_templates_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = agent_templates_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    folder = uniq("guides")
    await api.post("/api/storage/resources", json={"id": f"{folder}/a.md", "content_text": "# a guide"})
    folders = [{"name": "guide", "source": folder}]
    agent = await template(api, uniq, skills=folders, kind_folders=folders)
    # A file stored after the version was saved is in none of its folders, and a save of the lines adds it to none.
    await api.post("/api/storage/resources", json={"id": f"{folder}/b.md", "content_text": "# a later guide"})
    pinned = [{"name": "guide", "source": folder, "files": [f"{folder}/a.md"]}]
    csv_to_text = {"from_format": "text/csv", "to_format": TEXT}

    async def assert_active(version: int, conversions: list[dict[str, str]]) -> None:
        active = await api.get(f"/api/agents/{agent}")
        assert (active["version"], active["conversions"]) == (version, conversions)
        assert (active["skills"], active["kind_folders"]) == (pinned, pinned)

    await assert_active(1, [])

    place = await api.put(f"/api/media-formats/places/agents/{agent}", json={"conversions": [PDF_TO_TEXT]})
    assert (place["kind"], place["name"], place["owner"]) == ("agents", agent, key.owner_id)
    assert place["conversions"] == [{**PDF_TO_TEXT, "tool": READER, "loaded": True}]
    await assert_active(2, [PDF_TO_TEXT])

    lines = [argument for each in (PDF, "text/csv") for argument in ("--convert", f"{each}:{TEXT}")]
    command = ("media-formats", "places", "set", "agents", agent, *lines)
    printed = cli_json(run_tai(stack.origin(stack.port_a), key.token, tmp_path, *command))
    assert printed["conversions"] == [{**line, "tool": READER, "loaded": True} for line in (PDF_TO_TEXT, csv_to_text)]
    await assert_active(3, [PDF_TO_TEXT, csv_to_text])


@pytest.mark.needs("probe-tools", "store:redis")
async def test_stop_during_a_conversion_ends_the_turn_at_once_and_the_next_message_is_answered(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    # The tool records under the link it is given, then waits for a release this test never sends.
    await declare(api, OWN, "e2e_hold_until_released", PDF)
    session_id = await opened(api, await converting_template(api, uniq))
    notes = await uploaded_notes(api)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "read", "attachments": [notes]})
    link = f"{PUBLIC_BASE_URL}/api/interactions/media/{notes}"
    await first_record(sessions_stack, link, deadline=SESSION_DEADLINE, message="the conversion never began")
    waiting = await api.post(f"/api/sessions/{session_id}/input", json={"text": "next"})
    assert waiting["turn"] is None

    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}

    ended = await event(api, session_id, "turn.ended")
    assert (ended["turn"], ended["data"]["stopped"]) == (1, True)
    assert await turn_reply(api, session_id, count=2) == "echo: next"
    assert [frame["turn"] for frame in await events_named(api, session_id, "message.final")] == [2]
    (run,) = await ended_conversions(api)
    assert (run["tool"], run["outcome"]) == ("e2e_hold_until_released", "aborted")
    await close(api, session_id)
