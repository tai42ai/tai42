"""A REAL Postgres exercise of a session expired at once for a cause: its deadline, its cause and its command.

It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Without the opt-in the tests SKIP VISIBLY.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql, fetch_store_value

from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.sessions.expire_now import expire_session_now, session_expired_for

pytestmark = pytest.mark.integration

_OWNER = f"expiring-{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
async def store() -> AsyncIterator[None]:
    if os.environ.get("TAI42_SKELETON_REAL_PG") not in ("1", "true", "True"):
        pytest.skip("the session expiry's real-store tests are opt-in: set TAI42_SKELETON_REAL_PG=1")
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    yield
    await execute_store_sql("DELETE FROM sessions WHERE owner = %s", (_OWNER,))
    await release_loop_bound_resources()


async def _session(*, ended: bool = False, state: str = "idle") -> str:
    session_id = f"s-{uuid.uuid4().hex[:12]}"
    expires = datetime.now(UTC) + (timedelta(hours=-1) if ended else timedelta(hours=1))
    await execute_store_sql(
        "INSERT INTO sessions (id, owner, agent, agent_version, kind, state, keep_running, network, expires_at, "
        "expiry_cause, idle_shutdown_seconds) VALUES (%s, %s, 'assistant', 1, 'scripted', %s, false, 'none', %s, "
        "'lifetime', 600)",
        (session_id, _OWNER, state, expires),
    )
    return session_id


async def _value(sql: str, *params: Any) -> Any:
    return await fetch_store_value(sql, params)  # type: ignore[arg-type]


async def test_a_live_session_expires_now_for_the_cause_with_its_expire_command() -> None:
    session_id = await _session()

    assert await expire_session_now(session_id, "account_ended") is True

    assert await _value("SELECT expiry_cause FROM sessions WHERE id = %s", session_id) == "account_ended"
    assert await _value("SELECT expires_at <= now() FROM sessions WHERE id = %s", session_id) is True
    assert await _value("SELECT array_agg(kind) FROM session_commands WHERE session_id = %s", session_id) == ["expire"]


async def test_a_session_expired_for_the_cause_already_stands_expired_and_writes_nothing_more() -> None:
    session_id = await _session()
    await expire_session_now(session_id, "account_ended")

    assert await expire_session_now(session_id, "account_ended") is True

    assert await _value("SELECT count(*) FROM session_commands WHERE session_id = %s", session_id) == 1


async def test_a_session_stands_expired_for_the_cause_that_expired_it_and_for_no_other() -> None:
    session_id = await _session()
    assert await session_expired_for(session_id, "account_ended") is False

    await expire_session_now(session_id, "account_ended")

    assert await session_expired_for(session_id, "account_ended") is True
    assert await session_expired_for(session_id, "lifetime") is False
    assert await session_expired_for(await _session(ended=True), "lifetime") is True
    assert await session_expired_for("s-none", "account_ended") is False


@pytest.mark.parametrize(("ended", "state"), [(True, "idle"), (False, "closed")], ids=["past-deadline", "closed"])
async def test_a_session_ended_otherwise_is_left_to_its_own_end(ended: bool, state: str) -> None:
    session_id = await _session(ended=ended, state=state)

    assert await expire_session_now(session_id, "account_ended") is False

    assert await _value("SELECT expiry_cause FROM sessions WHERE id = %s", session_id) == "lifetime"
    assert await _value("SELECT count(*) FROM session_commands WHERE session_id = %s", session_id) == 0


async def test_no_session_of_the_id_is_nothing_written() -> None:
    assert await expire_session_now("s-none", "account_ended") is False
