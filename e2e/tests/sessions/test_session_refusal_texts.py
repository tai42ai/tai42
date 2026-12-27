"""The sessions routes' and the media door's refusals, each answered with its status and its text as the routes
document them."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.manifests.sessions import SESSIONS_MEDIA_DOCUMENT_MAX_BYTES, SESSIONS_PUT_FILE_MAX_BYTES
from tai42_e2e.media_uploads import media_upload
from tai42_e2e.session_log import event
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_an_open_of_an_agent_the_caller_does_not_reach_is_refused_404(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    missing = uniq("absent-agent").replace("_", "-")
    assert await refusal_of(api, "POST", "/api/sessions", json={"agent": missing}) == (
        404,
        f"agent {missing} is not yours or does not exist",
    )
    other = person(sessions_stack, uniq)
    theirs = await template(other, uniq)
    assert await refusal_of(api, "POST", "/api/sessions", json={"agent": theirs}) == (
        404,
        f"agent {theirs} is not yours or does not exist",
    )


async def test_the_acts_on_a_running_turn_and_on_no_turn_are_refused_with_their_texts(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    base = f"/api/sessions/{session_id}"
    assert await refusal_of(api, "POST", f"{base}/stop", json={}) == (409, "no turn is running or waiting")
    await api.post(f"{base}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    assert await refusal_of(api, "POST", f"{base}/close", json={}) == (
        409,
        "a turn is running; close with force to stop it",
    )
    assert await refusal_of(api, "POST", f"{base}/agent-version", json={}) == (409, "a turn is running")
    await close(api, session_id)


async def test_a_traversal_out_of_the_workspace_and_the_platform_s_marker_are_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    files = f"/api/sessions/{session_id}/files"
    # Access control refuses a request path with a dot segment before the door reads it.
    assert await refusal_of(api, "PUT", f"{files}/a/%2E%2E/%2E%2E/escape.txt", content=b"x") == (403, "Forbidden")
    marker = ".tai42-session"
    assert await refusal_of(api, "PUT", f"{files}/{marker}", content=b"x") == (400, f"path {marker} is the platform's")
    assert await refusal_of(api, "GET", f"{files}/{marker}") == (400, f"path {marker} is the platform's")
    await close(api, session_id)


async def test_every_route_of_another_person_s_session_answers_404(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person(sessions_stack, uniq)
    session_id = await opened(owner, await template(owner, uniq))
    stranger = person(sessions_stack, uniq)
    base = f"/api/sessions/{session_id}"
    not_yours = (404, f"session {session_id} is not yours or does not exist")
    acts: list[tuple[str, str, Any, bytes | None]] = [
        ("GET", base, None, None),
        ("POST", f"{base}/input", {"text": "hi"}, None),
        ("POST", f"{base}/stop", {}, None),
        ("POST", f"{base}/close", {}, None),
        ("POST", f"{base}/agent-version", {}, None),
        ("POST", f"{base}/rewind", {"turn": 1}, None),
        ("POST", f"{base}/fork", {}, None),
        ("GET", f"{base}/events", None, None),
        ("PUT", f"{base}/files/x.txt", None, b"x"),
        ("GET", f"{base}/files/AGENTS.md", None, None),
    ]
    for method, path, body, content in acts:
        assert await refusal_of(stranger, method, path, json=body, content=content) == not_yours, (method, path)
    await close(owner, session_id)


async def test_a_transfer_and_a_media_upload_past_their_bounds_and_a_type_no_one_accepts_are_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    too_big = b"x" * (SESSIONS_PUT_FILE_MAX_BYTES + 1)
    assert await refusal_of(api, "PUT", f"/api/sessions/{session_id}/files/big.bin", content=too_big) == (
        413,
        f"the transfer exceeds TAI_SANDBOX_PUT_FILE_MAX_BYTES ({SESSIONS_PUT_FILE_MAX_BYTES})",
    )

    body, headers = media_upload("long.txt", "text/plain", b"x" * (SESSIONS_MEDIA_DOCUMENT_MAX_BYTES + 1))
    assert await refusal_of(api, "POST", "/api/media", content=body, headers=headers) == (
        413,
        f"the file exceeds the media read bound ({SESSIONS_MEDIA_DOCUMENT_MAX_BYTES} bytes)",
    )
    body, headers = media_upload("blob.bin", "application/x-e2e-blob", bytes(range(1, 64)))
    assert await refusal_of(api, "POST", "/api/media", content=body, headers=headers) == (
        415,
        "application/x-e2e-blob is not an accepted media type",
    )
    await close(api, session_id)
