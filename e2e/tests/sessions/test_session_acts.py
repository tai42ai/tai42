"""A session's acts on the fake kind and the fake sandbox provider: fork, rewind, stop, a version move, the files and
media doors, the engine's own turn, each step's failure under its one rule, and a kind event that reports no frame.
"""

from __future__ import annotations

import io
import os
import tarfile
from collections.abc import Callable

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.media_uploads import media_upload
from tai42_e2e.session_files import WORKSPACE_ROOT, file_put, session_file
from tai42_e2e.session_log import event, event_names, events, final_text
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, workspace_disk
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_fork_opens_a_new_session_from_the_conversation_with_the_workspace(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    source = await opened(api, agent)
    await api.post(f"/api/sessions/{source}/input", json={"text": "hello"})
    await state(api, source, "idle")
    assert await refusal_of(api, "POST", f"/api/sessions/{source}/fork", json={"turn": 9}) == (
        404,
        f"session {source} has no turn 9",
    )
    forked = await api.post(f"/api/sessions/{source}/fork", json={"turn": 1})
    assert (forked["state"], forked["forked_from"]) == ("opening", {"session": source, "turn": 1})
    await event(api, forked["id"], "session.opened")
    marked = await event(api, source, "session.forked")
    assert marked["data"] == {"session": forked["id"], "turn": 1}
    assert await session_file(api, forked["id"], "AGENTS.md") == b"Answer in one line."
    assert await session_file(api, forked["id"], ".previous-build") == b"1"
    await close(api, source)
    await close(api, forked["id"])


async def test_a_fork_whose_kind_fork_fails_ends_both_logs_under_one_code(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings={"fail_at": "fork", "fail_text": "no engine state"})
    source = await opened(api, agent)
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    failed = await event(api, forked, "session.failed")
    refused = await event(api, source, "error")
    assert failed["data"] == refused["data"] == {"code": "fork_failed", "message": "no engine state"}
    names = await event_names(api, source)
    assert "session.forked" not in names
    await close(api, source)
    await close(api, forked)


async def test_a_rewind_resumes_the_session_before_a_turn(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    for text in ("one", "two"):
        await api.post(f"/api/sessions/{session_id}/input", json={"text": text})
        await state(api, session_id, "idle")
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 2})
    rewound = await event(api, session_id, "session.rewound")
    assert rewound["data"] == {"turn": 2, "files_restored": False}
    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/rewind", json={"turn": 2}) == (
        409,
        "turn 2 is not in the conversation: dropped by the rewind to 2",
    )
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "three"})
    started = await event(api, session_id, "turn.started", count=3)
    assert started["turn"] == 3
    await close(api, session_id)


async def test_a_stop_ends_the_held_turn_stopped(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/rewind", json={"turn": 1}) == (
        409,
        "a turn is running",
    )
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    ended = await event(api, session_id, "turn.ended")
    assert ended["data"]["stopped"] is True
    await close(api, session_id)


async def test_a_version_move_sleeps_the_compute_creates_it_again_and_rebuilds_with_the_previous_version(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    session_id = await opened(api, agent)
    await file_put(api, session_id, "notes/kept.txt", b"kept")
    before = (await api.get(f"/api/sessions/{session_id}"))["sandbox_session_id"]
    await api.post(f"/api/agents/{agent}/versions", json={"kind": "e2e-fake-kind", "instructions": "v2"})
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    moved = await event(api, session_id, "session.agent_version")
    assert moved["data"] == {"from": 1, "to": 2}
    detail = await api.get(f"/api/sessions/{session_id}")
    # The compute is created again over the same ledger row: its id is the platform's and stays.
    assert (detail["compute"], detail["sandbox_session_id"]) == ("running", before)
    names = await event_names(api, session_id)
    assert names.index("session.woke") < names.index("session.agent_version")
    assert await session_file(api, session_id, "notes/kept.txt") == b"kept"
    assert await session_file(api, session_id, "AGENTS.md") == b"v2"
    assert await session_file(api, session_id, ".previous-build") == b"1"
    await close(api, session_id)


async def test_the_files_door_puts_gets_and_lists_and_refuses_the_marker_s_neighbours(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = (await api.post("/api/sessions", json={"agent": await template(api, uniq)}))["id"]
    put = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/notes/a.txt", content=b"hello")
    assert put.json()["data"] == {"path": "notes/a.txt", "bytes": 5}
    assert await session_file(api, session_id, "notes/a.txt") == b"hello"
    listing = await api.request_raw(
        "GET", f"/api/sessions/{session_id}/files/notes", headers={"Accept": "application/json"}
    )
    assert [entry["name"] for entry in listing.json()["data"]["entries"]] == ["a.txt"]
    assert await refusal_of(api, "GET", f"/api/sessions/{session_id}/files/absent.txt") == (
        404,
        "absent.txt is not in the workspace",
    )
    await close(api, session_id)
    await state(api, session_id, "closed")
    assert await refusal_of(api, "GET", f"/api/sessions/{session_id}/files/notes/a.txt") == (
        409,
        f"session {session_id} is closed",
    )


async def test_a_listing_through_a_link_to_the_workspace_root_carries_no_marker(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await file_put(api, session_id, "seen.txt", b"seen")
    os.symlink(".", os.path.join(workspace_disk(sessions_stack.config.env[ROOT_SETTING], session_id), "rootlink"))
    listing = await api.request_raw(
        "GET", f"/api/sessions/{session_id}/files/rootlink", headers={"Accept": "application/json"}
    )
    assert listing.status_code == 200, listing.text
    names = {entry["name"] for entry in listing.json()["data"]["entries"]}
    assert "seen.txt" in names
    assert SESSION_MARKER_NAME not in names
    await close(api, session_id)


async def test_a_workspace_holding_a_link_to_the_marker_takes_its_own_directory_get_back(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await file_put(api, session_id, "seen.txt", b"seen")
    disk = workspace_disk(sessions_stack.config.env[ROOT_SETTING], session_id)
    os.symlink(SESSION_MARKER_NAME, os.path.join(disk, "m"))
    with open(os.path.join(disk, SESSION_MARKER_NAME), "rb") as marker:
        kept = marker.read()
    workspace = await session_file(api, session_id, WORKSPACE_ROOT)
    back = await api.request_raw(
        "PUT",
        f"/api/sessions/{session_id}/files/{WORKSPACE_ROOT}",
        content=workspace,
        headers={"Content-Type": "application/x-tar"},
    )
    assert back.status_code == 200, back.text
    assert os.readlink(os.path.join(disk, "m")) == SESSION_MARKER_NAME
    with open(os.path.join(disk, SESSION_MARKER_NAME), "rb") as marker:
        assert marker.read() == kept
    await close(api, session_id)


async def test_a_tar_put_whose_symbolic_link_entry_names_the_marker_with_a_trailing_slash_is_the_platform_s(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await file_put(api, session_id, "seen.txt", b"seen")
    disk = workspace_disk(sessions_stack.config.env[ROOT_SETTING], session_id)
    with open(os.path.join(disk, SESSION_MARKER_NAME), "rb") as marker:
        kept = marker.read()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        entry = tarfile.TarInfo(f"{SESSION_MARKER_NAME}/")
        entry.type = tarfile.SYMTYPE
        entry.linkname = "seen.txt"
        archive.addfile(entry)
    assert await refusal_of(
        api,
        "PUT",
        f"/api/sessions/{session_id}/files/{WORKSPACE_ROOT}",
        content=stream.getvalue(),
        headers={"Content-Type": "application/x-tar"},
    ) == (400, "path . is the platform's")
    assert not os.path.islink(os.path.join(disk, SESSION_MARKER_NAME))
    with open(os.path.join(disk, SESSION_MARKER_NAME), "rb") as marker:
        assert marker.read() == kept
    await close(api, session_id)


async def test_a_document_reaches_the_turn_s_inbox_a_later_input_holds_it_by_its_id_and_an_image_is_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    body, headers = media_upload("notes.txt", "text/plain", b"plain notes for the turn\n")
    uploaded = (await api.request_raw("POST", "/api/media", content=body, headers=headers)).json()["data"]
    assert (uploaded["kind"], uploaded["mime"]) == ("document", "text/plain")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "read", "attachments": [uploaded["media_id"]]})
    await state(api, session_id, "idle")
    assert "[.inbox/1/notes.txt text/plain]" in await final_text(api, session_id, 1)
    await api.post(f"/api/sessions/{session_id}/input", json={"attachments": [uploaded["media_id"]]})
    await state(api, session_id, "idle")
    assert "[.inbox/2/notes.txt text/plain]" in await final_text(api, session_id, 2)
    png = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"\x00" * 64
    body, headers = media_upload("shot.png", "image/png", png)
    image = (await api.request_raw("POST", "/api/media", content=body, headers=headers)).json()["data"]
    assert await refusal_of(
        api, "POST", f"/api/sessions/{session_id}/input", json={"attachments": [image["media_id"]]}
    ) == (400, "kind e2e-fake-kind accepts no images")
    await close(api, session_id)


async def test_the_engine_opens_a_turn_of_its_own_under_the_engine_door(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, keep_running=True, kind_settings={"engine_event": "scheduled-wakeup"})
    session_id = await opened(api, agent)
    started = await event(api, session_id, "turn.started")
    assert started["data"] == {"origin": {"source": "engine", "kind": "scheduled-wakeup"}}
    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, 1) == "engine: scheduled-wakeup"
    await close(api, session_id)


@pytest.mark.parametrize(
    ("named", "opened_kind", "ended_origin"),
    [
        ("end", None, {"source": "engine", "kind": "scheduled-wakeup"}),
        ("never", None, None),
        ("both", "scheduled-wakeup", None),
    ],
)
async def test_an_engine_turn_s_origin_kind_is_on_one_of_its_two_events_never_both(
    sessions_stack: TaiStack,
    uniq: Callable[[str], str],
    named: str,
    opened_kind: str | None,
    ended_origin: dict[str, str] | None,
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_event": "scheduled-wakeup", "engine_event_named": named}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    started = await event(api, session_id, "turn.started")
    ended = await event(api, session_id, "turn.ended")
    assert started["data"] == {"origin": {"source": "engine", "kind": opened_kind}}
    assert ended["data"].get("origin") == ended_origin
    await close(api, session_id)


async def test_a_start_that_raises_drops_the_input_and_fails_the_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"fail_at": "start", "fail_text": "down"}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "start_failed", "message": "down"}
    dropped = await event(api, session_id, "input.dropped")
    assert dropped["data"]["cause"] == "failed"
    assert "turn.started" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_placement_the_kind_fails_on_its_own_terms_takes_its_code(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"fail_at": "place", "fail_code": "token_rejected", "fail_text": "the engine refused its token"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "token_rejected", "message": "the engine refused its token"}
    assert (await event_names(api, session_id)).count("session.failed") == 1
    await close(api, session_id)


async def test_a_build_that_raises_fails_the_open(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings={"fail_at": "build", "fail_text": "no disk"})
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "open_failed", "message": "no disk"}
    await close(api, session_id)


async def test_a_shutdown_failure_fails_the_session_that_has_not_ended(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"fail_at": "shutdown", "fail_text": "the engine did not stop"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "shutdown_failed", "message": "the engine did not stop"}
    await close(api, session_id)


async def test_open_work_holds_a_plain_close_and_the_next_turn_finishes_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"background": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "start"})
    await event(api, session_id, "background.started")
    await state(api, session_id, "idle")
    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/close", json={}) == (
        409,
        "the session has 1 open work items; close with force to end them",
    )
    await close(api, session_id)
    lost = await event(api, session_id, "background.lost")
    assert (lost["turn"], lost["data"]["cause"]) == (1, "closed")


async def test_a_kind_event_with_no_frame_id_fails_the_turn_with_its_error(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"malformed": "frameless"}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.ended")
    logged = await events(api, session_id)
    (refused,) = [frame for frame in logged if frame["event"] == "error"]
    assert (refused["turn"], refused["data"]) == (
        1,
        {
            "code": "event_refused",
            "message": f"kind {FAKE_KIND} emitted message.final with no frame_id",
            "fails_turn": True,
        },
    )
    assert "message.final" not in [frame["event"] for frame in logged]
    await close(api, session_id)
