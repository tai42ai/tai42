"""The sessions a thread's messages go to: which they are, whether they may be closed, their close."""

from __future__ import annotations

from collections.abc import Callable

from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.session_acts import close_reached
from tai42_skeleton.operations.sessions.session_map import map_entry
from tai42_skeleton.operations.sessions.session_views import reached_session

from .backend import _require_backend


async def _agent_target_sessions(route_names: list[str], thread_id: str) -> list[SessionRecord]:
    """The session the thread's address goes to on each ``agent``-targeted route of ``route_names``: the close's.

    Each is as the caller reads it, the one the session map names for the address now. A ``session`` target's session
    is its own and is never closed here; a route with no entry has none. A session the caller does not reach is the
    close's ``404``.
    """
    manager = _require_backend()
    address = thread_address(thread_id)
    sessions: list[SessionRecord] = []
    for name in route_names:
        route = await manager.get_route(name)
        if route is None or route.target_kind != "agent":
            continue
        session_id = await map_entry("route", name, address)
        if session_id is not None:
            sessions.append(await reached_session(session_id))
    return sessions


async def closable_thread_sessions(
    route_names: list[str], thread_id: str, refusal: Callable[[SessionRecord], ConflictError | None]
) -> list[SessionRecord]:
    """The session of each agent-targeted route, reached and checked: the first ``refusal`` refuses is its ``409``."""
    sessions = await _agent_target_sessions(route_names, thread_id)
    for session in sessions:
        refused = refusal(session)
        if refused is not None:
            raise refused
    return sessions


async def close_thread_sessions(
    route_names: list[str],
    thread_id: str,
    *,
    force: bool,
    refusal: Callable[[SessionRecord], ConflictError | None],
) -> None:
    """Close the session the thread's address goes to on each agent-targeted route of ``route_names``.

    Every session is reached and, without ``force``, checked before any is closed, so a refusal closes none. Each is
    then closed through the one close operation.
    """
    if force:
        sessions = await _agent_target_sessions(route_names, thread_id)
    else:
        sessions = await closable_thread_sessions(route_names, thread_id, refusal)
    for session in sessions:
        await close_reached(session, force)
