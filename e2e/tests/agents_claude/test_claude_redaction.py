"""The redaction of a ``claude_code`` session's kept transcript after a turn: a secret value the turn kept rewritten
at the engine's shutdown where the deployment asks for it and kept where it does not, and a value replaced between
turns rewritten with the one before it."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import SESSION_DEADLINE, close
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.scripted_engine.wire import credentials

from ._claude_support import engine_home, played, playing, written_down

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:claude_code", "files", "process:restart", "mutable"
)

_KEPT = {"turn": [{"kept": True}]}
_SCRUB_SETTING = "TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT"


@pytest.fixture(params=[True, False], ids=["redacted", "kept"])
def scrub_stack(claude_agent_stack: TaiStack, request: pytest.FixtureRequest) -> Iterator[tuple[TaiStack, bool]]:
    """The set's stack with the transcript's redaction on or off, and which."""
    scrub: bool = request.param
    with deployment_settings(claude_agent_stack, {_SCRUB_SETTING: str(scrub).lower()}):
        yield claude_agent_stack, scrub


async def _store_after_shutdown(home: Path, turns: int = 1) -> list[dict[str, str]]:
    """The kept transcript's lines once ``turns`` kept it and the engine's shutdown removed its credential files."""

    async def shut_down() -> bool:
        return not (home / credentials.CREDENTIALS_DIRECTORY).exists()

    await wait_for_async(shut_down, deadline=SESSION_DEADLINE, message=f"{home} kept its credential files")
    *_, kept = await written_down(home, "kept", turns)
    store = home.parent / kept["path"]
    return [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]


async def test_a_value_a_turn_kept_is_rewritten_at_the_engine_s_shutdown_only_where_the_deployment_asks(
    scrub_stack: tuple[TaiStack, bool], uniq: Callable[[str], str]
) -> None:
    stack, scrub = scrub_stack
    api, session_id = await playing(stack, uniq)
    await played(api, session_id, **_KEPT)

    home = engine_home(stack, session_id)
    (handed,) = await written_down(home, "credentials", 1)
    value = handed["files"]["ANTHROPIC_API_KEY"]
    assert await _store_after_shutdown(home) == [{"ANTHROPIC_API_KEY": "[REDACTED]" if scrub else value}]
    await close(api, session_id)


async def test_a_value_replaced_between_turns_is_rewritten_as_the_one_before_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    with deployment_settings(claude_agent_stack, {_SCRUB_SETTING: "true"}):
        api, session_id = await playing(claude_agent_stack, uniq)
        await played(api, session_id, **_KEPT)
        (connection,) = (await api.get("/api/connections"))["items"]
        replaced = {"fields": {"anthropic_api_key": uniq("replaced")}}
        await api.post(f"/api/connections/{connection['connection_id']}/reconnect", json=replaced)
        await played(api, session_id, **_KEPT)

        home = engine_home(claude_agent_stack, session_id)
        first, second = await written_down(home, "credentials", 2)
        assert first["files"] != second["files"]
        redacted = {"ANTHROPIC_API_KEY": "[REDACTED]"}
        assert await _store_after_shutdown(home, turns=2) == [redacted, redacted]
        await close(api, session_id)
