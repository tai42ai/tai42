"""The owner terminal's start: the request sent, and the text of every refusal."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from claude_agent_sdk import ClaudeSDKClient, ProcessError

from tai42_agents.claude_code.engine.owner_terminal import refused_for_signin, start_owner_terminal
from tai42_agents.claude_code.engine.protocol import ConnectionSignin, SettingSignin


class _Query:
    """The SDK client's control channel: records each request and gives one outcome."""

    def __init__(self, outcome: dict[str, Any] | BaseException) -> None:
        self.sent: list[tuple[dict[str, Any], float]] = []
        self._outcome = outcome

    async def _send_control_request(self, request: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        self.sent.append((request, timeout))
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class _Client:
    def __init__(self, outcome: dict[str, Any] | BaseException) -> None:
        self._query = _Query(outcome)


def _start(client: _Client) -> str | None:
    return asyncio.run(start_owner_terminal(cast(ClaudeSDKClient, client), "session-1", 60))


def test_the_request_names_the_session_and_a_success_is_no_refusal() -> None:
    client = _Client({"session_url": "https://claude.ai/code/x"})

    assert _start(client) is None
    assert client._query.sent == [({"subtype": "remote_control", "enabled": True, "name": "session-1"}, 60)]


def test_an_error_response_is_the_binarys_text() -> None:
    text = "Remote Control requires a claude.ai subscription."

    assert _start(_Client(Exception(text))) == text


def test_no_answer_in_time_is_the_kinds_text() -> None:
    unanswered = Exception("Control request timeout: remote_control")
    unanswered.__cause__ = TimeoutError()

    assert _start(_Client(unanswered)) == (
        "the engine did not answer the owner terminal's start within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (60)"
    )


def test_a_process_that_failed_is_no_refusal() -> None:
    failure = ProcessError("the process ended", exit_code=1)

    with pytest.raises(ProcessError) as raised:
        _start(_Client(failure))

    assert raised.value is failure


@pytest.mark.parametrize(
    ("signin", "named"),
    [
        (ConnectionSignin(way="api_key", label="Anthropic API key"), "Anthropic API key"),
        (SettingSignin(setting="TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL"), "the deployment's credential"),
    ],
)
def test_another_signin_is_refused_by_its_name(signin: ConnectionSignin | SettingSignin, named: str) -> None:
    assert refused_for_signin(signin) == (
        f"the owner terminal needs the Claude sign-in; this session runs on {named}: "
        "connect claude_code with the Claude sign-in"
    )
