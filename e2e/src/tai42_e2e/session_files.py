"""A session's workspace through the files door: a file read and written, and what the fake engine recorded there —
its acts and the latest attach it acknowledged."""

from __future__ import annotations

from typing import Any

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine_state import ATTACHED_FILE, ENGINE_ACTS_FILE

#: The workspace itself as a files route's ``{path}``: its dot segment percent-encoded, since a client drops a bare
#: ``.`` segment from a URL (RFC 3986 § 5.2.4) and the route would get no path.
WORKSPACE_ROOT = "%2E"


async def session_file(api: ApiClient, session_id: str, path: str) -> bytes:
    """What the files door serves of the workspace file ``path``; the read is answered ``200``."""
    got = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{path}")
    assert got.status_code == 200, got.text
    return got.content


async def file_put(api: ApiClient, session_id: str, path: str, data: bytes) -> None:
    """Write ``data`` to the workspace file ``path`` through the files door; the write is answered ``200``."""
    put = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/{path}", content=data)
    assert put.status_code == 200, put.text


async def engine_acts(api: ApiClient, session_id: str) -> list[str]:
    """Each act the fake engine recorded in the session's workspace, in order."""
    return (await session_file(api, session_id, ENGINE_ACTS_FILE)).decode().split()


async def attach_acknowledged(api: ApiClient, session_id: str) -> dict[str, Any]:
    """What the latest ``kind.attach`` of the session acknowledged, once the fake kind wrote it to its workspace."""

    async def written() -> dict[str, Any] | None:
        read = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ATTACHED_FILE}")
        return read.json() if read.status_code == 200 else None

    return await wait_for_async(written, deadline=TAKE_OVER_DEADLINE, message=f"session {session_id} never attached")


__all__ = [
    "WORKSPACE_ROOT",
    "attach_acknowledged",
    "engine_acts",
    "file_put",
    "session_file",
]
