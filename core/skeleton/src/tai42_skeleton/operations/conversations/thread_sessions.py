"""The sessions a thread's messages go to, and the sessions that still owe the thread's address a reply.

Which the first are, whether they may be closed, their close; which the second are, and the wait for what they owe.
"""

from __future__ import annotations

from collections.abc import Callable

from tai42_contract.errors import UnavailableError
from tai42_contract.sessions import SessionRecord
from tai42_kit.db import component_store_configured

from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.session_acts import close_reached
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim, map_entry
from tai42_skeleton.operations.sessions.session_views import reached_session
from tai42_skeleton.operations.sessions.turn_wait import until_owed_replies_sent
from tai42_skeleton.sessions.event_wait import WaitBoundPassedError
from tai42_skeleton.sessions.queue import pending_engine_turn_sessions, route_unanswered_input_messages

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


def _thread_owed_reply(thread_id: str, session_id: str, seconds: float) -> UnavailableError:
    """The 503 for a reply a session still owes the thread's address past the sync door's wait."""
    return UnavailableError(
        f"conversation thread {thread_id!r} is busy: session {session_id} still owes its address a reply; "
        f"the sync door's {seconds}s wait for it elapsed; retry once it is sent"
    )


async def _until_thread_answered(route_names: list[str], thread_id: str) -> None:
    """Under the thread's hold, return once no session still owes the thread's address, whichever the map names now.

    A session owes the address the replies of the thread's messages it took, read from its commands not done — so
    an ended session the address moved on from, a reply of it unsent, is waited for too — and, opened for the
    address by one of the thread's routes, its engine's turns' finals while an engine turn of it is not done. The
    holder sends what a stopped or failed turn, or a dropped input, owes after the end that released the thread's
    order, so the teardown waits for it; past ``sync_door_wait_seconds`` the wait is the retriable 503.
    A deployment with no skeleton database has no sessions, so none owes a reply.
    """
    from tai42_skeleton.conversations.caps import get_turn_caps

    if not component_store_configured(SKELETON_COMPONENT):
        return
    store = _require_backend().records
    seconds = get_turn_caps().settings.sync_door_wait_seconds
    address = thread_address(thread_id)
    owed_by_session: dict[str, set[str]] = {}
    engine_sessions: set[str] = set()
    for name in route_names:
        for session_id, message_ids in (await route_unanswered_input_messages(name)).items():
            owed_by_session.setdefault(session_id, set()).update(message_ids)
        claim = RecordKeyClaim(kind="route", name=name, key=address)
        engine_sessions |= await pending_engine_turn_sessions(claim.origin)
    for session_id in sorted(owed_by_session.keys() | engine_sessions):
        owed = frozenset(
            [
                message_id
                for message_id in owed_by_session.get(session_id, set())
                if (record := await store.get_record(message_id)) is not None and record.thread_id == thread_id
            ]
        )
        engine_turns = session_id in engine_sessions
        if not owed and not engine_turns:
            continue
        try:
            await until_owed_replies_sent(session_id, owed, engine_turns=engine_turns, bound_seconds=seconds)
        except WaitBoundPassedError as exc:
            raise _thread_owed_reply(thread_id, session_id, seconds) from exc


async def close_thread_sessions_and_await_owed_replies(
    route_names: list[str],
    thread_id: str,
    *,
    force: bool,
    refusal: Callable[[SessionRecord], ConflictError | None],
) -> None:
    """The close under the thread's hold, then the wait for what any session still owes the thread's address.

    The close is ``close_thread_sessions``.
    """
    await close_thread_sessions(route_names, thread_id, force=force, refusal=refusal)
    await _until_thread_answered(route_names, thread_id)
