"""The second worker of the session map's cross-worker test: a process of its own that fires a record's key once.

A ``spawn`` child imports the function it runs by this module's ``tests.sessions`` name. It runs over the stores the
parent's environment names, binds a fresh app, installs the template's kind under its name and opens the key's session
as the deployment principal. Its hold on the session it opens is left to the parent worker, which serves the session.
"""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.sessions import SessionOriginKind


def first_fire_on_another_worker(
    agent: str, kind_name: str, record: SessionOriginKind, name: str, key: str, out: Connection
) -> None:
    """Fire ``(record, name, key)``'s first fire at the template ``agent``; report the session's id, or the failure."""
    from tai42_contract.app import tai42_app
    from tai42_kit.loop_bound import release_loop_bound_resources
    from tests.operations.sessions._kinds import kind_item
    from tests.sessions._scripted_kind import ScriptedKind

    from tai42_skeleton.app.build import build_app
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
    from tai42_skeleton.operations.sessions import session_open
    from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
    from tai42_skeleton.sessions.kind_registry import register_agent_kind

    async def held_by_the_parent(_session_id: str) -> None:
        return None

    async def fired() -> str:
        try:
            with execution_identity_scope(DEPLOYMENT_IDENTITY):
                return await session_open.record_key_session_opened(
                    agent,
                    RecordKeyClaim(kind=record, name=name, key=key),
                )
        finally:
            await release_loop_bound_resources()

    tai42_app.bind(build_app())
    kind = ScriptedKind(kind_name)
    register_agent_kind(kind, kind_item(kind_name))
    session_open.hold_and_serve = held_by_the_parent
    try:
        out.send(("opened", asyncio.run(fired())))
    except Exception as failure:
        out.send(("failed", repr(failure)))
    finally:
        out.close()
