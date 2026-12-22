"""The two upload doors of the sessions family declare their body bound and its refusal to the body-limit middleware."""

from __future__ import annotations

import json

from starlette.types import Message, Receive, Scope, Send
from tai42_kit.interactions import media_ingest_cap_settings
from tai42_kit.sandbox.settings import sandbox_settings

from tai42_skeleton.app.route_registry import load_all_routes
from tai42_skeleton.middleware import body_limit
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware


def _declared_bound(path: str, method: str) -> int | None:
    (meta,) = [m for m in load_all_routes() if m.path == path and method in m.methods]
    return meta.max_body_bytes


def test_the_files_put_is_bounded_by_the_put_file_bound() -> None:
    bound = _declared_bound("/api/sessions/{session_id}/files/{path:path}", "PUT")
    assert bound == sandbox_settings().put_file_max_bytes


def test_the_media_door_admits_its_largest_media_read_bound_with_its_multipart_framing() -> None:
    bound = _declared_bound("/api/media", "POST")
    assert bound is not None
    assert bound > media_ingest_cap_settings().max_cap


async def _refusal_past_the_bound(path: str, template: str, method: str) -> tuple[int, dict[str, str]]:
    bound = _declared_bound(template, method)
    assert bound is not None
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(b"content-length", str(bound + 1).encode())],
        "query_string": b"",
    }
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    async def never_reached(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("the body past the bound reached the route")

    body_limit._reset_body_limit_route_matchers_cache()
    await BodyLimitMiddleware(never_reached)(scope, receive, send)
    (start,) = [message for message in sent if message["type"] == "http.response.start"]
    (body,) = [message for message in sent if message["type"] == "http.response.body"]
    return int(start["status"]), json.loads(body["body"])


async def test_a_files_put_past_its_bound_is_refused_with_the_transfer_bound_s_text() -> None:
    status, body = await _refusal_past_the_bound(
        "/api/sessions/s1/files/data.bin", "/api/sessions/{session_id}/files/{path:path}", "PUT"
    )
    limit = sandbox_settings().put_file_max_bytes
    assert (status, body) == (413, {"error": f"the transfer exceeds TAI_SANDBOX_PUT_FILE_MAX_BYTES ({limit})"})


async def test_a_media_upload_past_its_bound_is_refused_with_the_media_read_bound_s_text() -> None:
    status, body = await _refusal_past_the_bound("/api/media", "/api/media", "POST")
    cap = media_ingest_cap_settings().max_cap
    assert (status, body) == (413, {"error": f"the file exceeds the media read bound ({cap} bytes)"})
