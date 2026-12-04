"""A sensitive ask raised inside a session, on a REAL Postgres and Redis: its answer returned wrapped, kept nowhere.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AskAnswer
from tai42_contract.secrets import SecretValue
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.interactions import answer_interaction
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .conftest import SessionWorld, command_payloads, notifications_on_the_real_redis, until_commands_done

pytestmark = pytest.mark.integration

_ASKS = "ask_probe_sensitive"


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def test_a_bridge_call_s_sensitive_ask_returns_its_answer_wrapped_and_its_command_releases_it(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    received: list[Any] = []

    @tai42_app.tools.tool(force=True)
    async def ask_probe_sensitive(question: str) -> str:
        """Ask the session's owner ``question`` for a secret and keep what the ask returned."""
        answered = await tai42_app.interactions.ask(question, sensitive=True)
        assert isinstance(answered, AskAnswer)
        received.append(answered.answer)
        return "kept"

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["ask_probe_*"]')
    reset_all_settings()
    notifications_on_the_real_redis(monkeypatch)
    try:
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "API token?"})]
        session_id = await world.opened()
        await world.turn_held(session_id, "connect")
        (asked,) = await world.until_event(session_id, "ask")

        async def answered() -> bool:
            # The log holds the ask before the machinery does: the answer waits for its persist.
            try:
                await answer_interaction(asked.data["ask_id"], "s3cr3t")
            except NotFoundError:
                return False
            return True

        await world.until(answered)

        async def returned() -> bool:
            return bool(world.kind.bridge_results)

        await world.until(returned)
        (answer,) = received
        assert isinstance(answer, SecretValue)
        assert answer.reveal() == "s3cr3t"
        await until_commands_done(world, session_id, "answer")
        (payload,) = await command_payloads(session_id, "answer")
        assert set(payload) == {"ask_id", "answered_by"}
        assert payload["ask_id"] == asked.data["ask_id"]
        world.kind.hold_turn.set()
    finally:
        tai42_app.tools.remove_tool(_ASKS)
