"""The redaction of a ``claude_code`` session's kept transcript after a turn, its engine and Claude Code real and its
model scripted: a secret value the turn's transcript kept rewritten at the engine's shutdown where the deployment
asks for it and kept where it does not, and a value replaced between turns rewritten as the one before it."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tai42_e2e.engine_code import credentials
from tai42_e2e.engine_home_files import transcripts
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for_async

from ._claude_support import (
    DONE,
    SCRIPTED_LEG,
    claude_session,
    engine_home,
    sent_turn,
    session_home,
    signed_in,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files", "process:restart", "mutable"),
    SCRIPTED_LEG,
]

_SCRUB_SETTING = "TAI_MCP_SANDBOX_SCRUB_TRANSCRIPT"
_REDACTED = "[REDACTED]"


@pytest.fixture(params=[True, False], ids=["redacted", "kept"])
def scrub_stack(claude_agent_stack: TaiStack, request: pytest.FixtureRequest) -> Iterator[tuple[TaiStack, bool]]:
    """The set's stack with the transcript's redaction on or off, and which."""
    scrub: bool = request.param
    with deployment_settings(claude_agent_stack, {_SCRUB_SETTING: str(scrub).lower()}):
        yield claude_agent_stack, scrub


async def _keyed(api: ApiClient, key: str) -> None:
    """Reconnect the person's one connection on the key ``key``."""
    (connection,) = (await api.get("/api/connections"))["items"]
    await api.post(
        f"/api/connections/{connection['connection_id']}/reconnect", json={"fields": {"anthropic_api_key": key}}
    )


async def _ran_naming(api: ApiClient, session_id: str, key: str) -> None:
    """A turn whose prompt names ``key``, run to its end; the transcript Claude Code keeps holds it."""
    await turn_ended(api, session_id, await sent_turn(api, session_id, f"the key is {key}"))


def _holding(home: Path, value: str) -> list[Path]:
    """The files under ``home`` that hold ``value``."""
    files = [path for path in home.rglob("*") if path.is_file() and not path.is_symlink()]
    return [path for path in files if value.encode() in path.read_bytes()]


async def _transcript_after_shutdown(stack: TaiStack, session_id: str) -> str:
    """The text of the transcript Claude Code kept, once the engine's shutdown removed its credential files."""
    home = engine_home(stack, session_id)

    async def shut_down() -> bool:
        return not (home / credentials.CREDENTIALS_DIRECTORY).exists()

    await wait_for_async(shut_down, deadline=SESSION_DEADLINE, message=f"{home} kept its credential files")
    (transcript,) = transcripts(home)
    return transcript.read_text(encoding="utf-8")


@pytest.mark.timeout(240)
async def test_a_value_a_turn_kept_is_rewritten_at_the_engine_s_shutdown_only_where_the_deployment_asks(
    scrub_stack: tuple[TaiStack, bool], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, scrub = scrub_stack
    key = uniq("secret-key")
    llm_stub.script([DONE])
    api = await signed_in(stack, uniq)
    await _keyed(api, key)
    session_id = await claude_session(api, uniq)
    await _ran_naming(api, session_id, key)

    kept = await _transcript_after_shutdown(stack, session_id)
    assert (key in kept, _REDACTED in kept) == ((False, True) if scrub else (True, False))
    if scrub:
        assert _holding(session_home(stack, session_id), key) == []
    await close(api, session_id)


@pytest.mark.timeout(240)
async def test_a_value_replaced_between_turns_is_rewritten_as_the_one_before_it(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    first, second = uniq("first-key"), uniq("second-key")
    llm_stub.script([DONE, DONE])
    with deployment_settings(claude_agent_stack, {_SCRUB_SETTING: "true"}):
        api = await signed_in(claude_agent_stack, uniq)
        await _keyed(api, first)
        session_id = await claude_session(api, uniq)
        await _ran_naming(api, session_id, first)
        await _keyed(api, second)
        await _ran_naming(api, session_id, second)

        kept = await _transcript_after_shutdown(claude_agent_stack, session_id)
        assert (first in kept, second in kept, _REDACTED in kept) == (False, False, True)
        home = session_home(claude_agent_stack, session_id)
        assert _holding(home, first) == _holding(home, second) == []
        await close(api, session_id)
