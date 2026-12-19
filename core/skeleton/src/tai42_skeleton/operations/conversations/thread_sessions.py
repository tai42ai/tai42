"""The sessions a thread's messages go to.

Which they are, whether they may be closed, their close, and the wait for the replies they still owe the thread's
address.
"""

from __future__ import annotations

from collections.abc import Callable

from tai42_contract.errors import UnavailableError
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions.session_acts import close_reached
from tai42_skeleton.operations.sessions.session_map import map_entry
from tai42_skeleton.operations.sessions.session_views import reached_session
from tai42_skeleton.operations.sessions.turn_wait import until_owed_replies_sent
from tai42_skeleton.sessions.event_wait import WaitBoundPassedError
from tai42_skeleton.sessions.queue import unanswered_input_messages

from .backend import _require_backend


async def _agent_and_session_target_sessions(route_names: list[str], thread_id: str) -> list[tuple[str, str]]:
    """The session the thread's messages go to on each route, with the route's target kind.

    An ``agent`` target's is the one the session map gives the thread's address; a ``session`` target's is its own.
    """
    manager = _require_backend()
    address = thread_address(thread_id)
    sessions: list[tuple[str, str]] = []
    for name in route_names:
        route = await manager.get_route(name)
        if route is None:
            continue
        if route.target_kind == "session":
            sessions.append((route.target_kind, route.target_name))
        elif route.target_kind == "agent":
            session_id = await map_entry("route", name, address)
            if session_id is not None:
                sessions.append((route.target_kind, session_id))
    return sessions


async def _agent_target_sessions(route_names: list[str], thread_id: str) -> list[SessionRecord]:
    """The session of each agent-targeted route of ``route_names``, as the caller reads it: the close's.

    A session the caller does not reach is the close's ``404``.
    """
    return [
        await reached_session(session_id)
        for kind, session_id in await _agent_and_session_target_sessions(route_names, thread_id)
        if kind == "agent"
    ]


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
    """Under the thread's hold, return once no session the thread's messages go to still owes the thread's address.

    A session owes the address the replies of the thread's messages it took; the ``agent`` target's session, opened for
    the thread's address, owes it its engine's turns' finals too, while a ``session`` target's session answers the
    thread from the thread's messages alone. The holder sends what a stopped or failed turn, or a dropped input, owes
    after the end that released the thread's order, so the teardown waits for it; past ``sync_door_wait_seconds`` the
    wait is the retriable 503.
    """
    from tai42_skeleton.conversations.caps import get_turn_caps

    store = _require_backend().records
    seconds = get_turn_caps().settings.sync_door_wait_seconds
    for kind, session_id in await _agent_and_session_target_sessions(route_names, thread_id):
        owed = frozenset(
            [
                message_id
                for message_id in await unanswered_input_messages(session_id)
                if (record := await store.get_record(message_id)) is not None and record.thread_id == thread_id
            ]
        )
        engine_turns = kind == "agent"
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
    """The close under the thread's hold: ``close_thread_sessions``, then the wait for what its sessions owe."""
    await close_thread_sessions(route_names, thread_id, force=force, refusal=refusal)
    await _until_thread_answered(route_names, thread_id)
