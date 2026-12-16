"""The Claude sign-in: the state read, the address, the question, every end with its text, and the failure record."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tai42_kit.process_testing import process_has_ended

from tai42_agents.claude_code.engine.login import (
    LoginReadError,
    LoginState,
    SignInError,
    address_from_output,
    clear_login_failed,
    failure_message,
    login_failed_stands,
    mark_login_failed,
    read_login_state,
    sign_in,
)
from tai42_agents.claude_code.engine.protocol import AnswerFrame

from ._claude_login_process import ADDRESS, FOREVER, read_record, write_claude
from ._session_home import enter_session_home
from ._waits import until

QUESTION = (
    "Sign in to Claude for this session. Open https://claude.ai/oauth/authorize?code=true&state=abc in your browser, "
    "sign in with your Claude subscription, and paste here the code the page shows. The code is used once; the "
    "sign-in stays on this session's private disk and the platform never reads it."
)
OPENING = "Opening browser to sign in…\nIf the browser didn't open, visit:\n"
PROMPT = "Paste code here if prompted > "
PLAIN = ["out", f"{OPENING}{ADDRESS}\n{PROMPT}"]
HYPERLINK = ["out", f"{OPENING}\x1b]8;;{ADDRESS}\x07{ADDRESS}\x1b]8;;\x07\n{PROMPT}"]

#: A deadline the process always meets, and one it is meant to miss after it wrote what the test scripts.
AMPLE = 60
SHORT = 2

ANSWERED = AnswerFrame(id="1", ask_id="a", outcome="answered", answer="the#code")
EXPIRED = AnswerFrame(id="1", ask_id="a", outcome="expired")
WITHDRAWN = AnswerFrame(id="1", ask_id="a", outcome="withdrawn", cause="cancelled")

#: What stderr holds, and how it follows a cause: the last two lines, the tail's length in every test.
TAILS = [("", ""), ("dropped\nfirst\nsecond\n", ": first\nsecond")]


@pytest.fixture(autouse=True)
def engine_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The engine's home, in a session home of the test's own."""
    return enter_session_home(tmp_path, monkeypatch)


def _status(**members: Any) -> list[Any]:
    return ["out", json.dumps({"loggedIn": True, "loginExpiresAt": None, "authMethod": "claude.ai"} | members)]


def _read(engine_home: Path, binary: str, timeout_seconds: float = AMPLE) -> LoginState:
    return asyncio.run(read_login_state(engine_home, binary, timeout_seconds, 2))


class _Person:
    """Records each question, waits for what the test sets, and gives the outcome."""

    def __init__(self, outcome: AnswerFrame | Exception, until: Callable[[], bool] = lambda: True) -> None:
        self.asked: list[tuple[str, str]] = []
        self._outcome = outcome
        self._until = until

    async def __call__(self, question: str, answer_format: str) -> AnswerFrame:
        self.asked.append((question, answer_format))
        await until(self._until)
        # The loop's own turn to hear of what the test waited for.
        await asyncio.sleep(0.1)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


def _sign_in(engine_home: Path, binary: str, person: _Person, timeout_seconds: float = AMPLE) -> None:
    asyncio.run(sign_in(engine_home, binary, person, timeout_seconds, 2))


# --- The state read -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("members", "exit_code", "state"),
    [
        ({"loggedIn": False, "authMethod": "none"}, 1, LoginState.ABSENT),
        ({}, 0, LoginState.PRESENT),
        ({"loginExpiresAt": (datetime.now(UTC) + timedelta(days=1)).isoformat()}, 0, LoginState.PRESENT),
        ({"loginExpiresAt": "2026-01-02T03:04:05.678Z"}, 0, LoginState.EXPIRED),
        ({"loginExpiresAt": "2026-01-02T03:04:05"}, 0, LoginState.EXPIRED),
    ],
)
def test_the_state_is_what_the_status_prints_whatever_its_exit(
    engine_home: Path, tmp_path: Path, members: dict[str, Any], exit_code: int, state: LoginState
) -> None:
    binary = write_claude(tmp_path, _status(**members), ["exit", exit_code])

    assert _read(engine_home, binary) is state
    record = read_record(tmp_path)
    assert record["arguments"] == ["auth", "status", "--json"]
    assert record["cwd"] == str(tmp_path)


def test_a_recorded_failure_is_the_state_whatever_the_status_says(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(tmp_path, _status())
    mark_login_failed(engine_home)

    assert _read(engine_home, binary) is LoginState.FAILED


@pytest.mark.parametrize(("stderr", "tail"), TAILS)
def test_a_status_that_does_not_end_is_refused_and_ended(
    engine_home: Path, tmp_path: Path, stderr: str, tail: str
) -> None:
    binary = write_claude(tmp_path, ["err", stderr], FOREVER)

    with pytest.raises(LoginReadError) as raised:
        _read(engine_home, binary, SHORT)

    assert str(raised.value) == (
        f"the sign-in status read did not end within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (2){tail}"
    )
    assert process_has_ended(read_record(tmp_path)["pid"])


@pytest.mark.parametrize(
    "printed",
    [
        "",
        "not json",
        "[]",
        "[" * 200_000,
        '{"loggedIn": true}',
        '{"loginExpiresAt": null}',
        '{"loggedIn": "true", "loginExpiresAt": null}',
        '{"loggedIn": true, "loginExpiresAt": 5}',
        '{"loggedIn": true, "loginExpiresAt": "soon"}',
    ],
    ids=["nothing", "text", "array", "nesting", "no date", "no login", "login type", "date type", "date text"],
)
def test_an_unreadable_status_is_refused(engine_home: Path, tmp_path: Path, printed: str) -> None:
    binary = write_claude(tmp_path, ["out", printed], ["exit", 3])

    with pytest.raises(LoginReadError) as raised:
        _read(engine_home, binary)

    assert str(raised.value) == "the sign-in status read printed no readable status (3)"


def test_an_unreadable_status_carries_the_stderrs_tail(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(tmp_path, ["err", "dropped\nfirst\nsecond\n"], ["exit", 3])

    with pytest.raises(LoginReadError) as raised:
        _read(engine_home, binary)

    assert str(raised.value) == "the sign-in status read printed no readable status (3): first\nsecond"


# --- The address ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        ADDRESS,
        f"  {ADDRESS}  ",
        f"\x1b]8;;{ADDRESS}\x07{ADDRESS}\x1b]8;;\x07",
        f"\x1b]8;;{ADDRESS}\x1b\\{ADDRESS}\x1b]8;;\x1b\\",
    ],
)
def test_the_address_is_the_line_after_visit_without_its_escapes(line: str) -> None:
    assert address_from_output(["Opening browser", "If the browser didn't open, visit: ", line, PROMPT]) == ADDRESS


@pytest.mark.parametrize(
    "lines",
    [[], ["Opening browser", ADDRESS], ["If the browser didn't open, visit:"], ["visit:", "no", ADDRESS]],
)
def test_output_that_names_no_address_has_none(lines: list[str]) -> None:
    assert address_from_output(lines) is None


# --- The sign-in ----------------------------------------------------------------------------


@pytest.mark.parametrize("output", [PLAIN, HYPERLINK])
def test_the_code_answered_completes_the_sign_in_and_clears_the_failure(
    engine_home: Path, tmp_path: Path, output: list[Any]
) -> None:
    binary = write_claude(tmp_path, output, ["read"], ["exit", 0])
    mark_login_failed(engine_home)
    person = _Person(ANSWERED)

    _sign_in(engine_home, binary, person)

    assert person.asked == [(QUESTION, "text")]
    record = read_record(tmp_path)
    assert record["arguments"] == ["auth", "login", "--claudeai"]
    assert record["cwd"] == str(tmp_path)
    assert record["read"] == ["the#code\n"]
    assert not login_failed_stands(engine_home)


def test_an_address_printed_in_pieces_is_read_whole(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(
        tmp_path, ["out", OPENING + ADDRESS[:20]], ["sleep", 0.2], ["out", ADDRESS[20:] + "\n"], ["read"], ["exit", 0]
    )
    person = _Person(ANSWERED)

    _sign_in(engine_home, binary, person)

    assert person.asked == [(QUESTION, "text")]


@pytest.mark.parametrize(("stderr", "tail"), TAILS)
def test_no_address_in_time_ends_the_process_and_asks_nothing(
    engine_home: Path, tmp_path: Path, stderr: str, tail: str
) -> None:
    binary = write_claude(tmp_path, ["err", stderr], ["out", "Opening browser to sign in…\n"], FOREVER)
    person = _Person(ANSWERED)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, person, SHORT)

    assert str(raised.value) == (
        f"the sign-in process printed no address within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (2){tail}"
    )
    assert person.asked == []
    assert process_has_ended(read_record(tmp_path)["pid"])


@pytest.mark.parametrize(("stderr", "tail"), TAILS)
def test_an_exit_before_an_address_asks_nothing(engine_home: Path, tmp_path: Path, stderr: str, tail: str) -> None:
    binary = write_claude(tmp_path, ["err", stderr], ["exit", 4])
    person = _Person(ANSWERED)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, person)

    assert str(raised.value) == f"the sign-in process ended (4){tail}"
    assert person.asked == []


@pytest.mark.parametrize(("stderr", "tail"), TAILS)
def test_a_refused_code_keeps_the_failure(engine_home: Path, tmp_path: Path, stderr: str, tail: str) -> None:
    binary = write_claude(tmp_path, PLAIN, ["read"], ["err", stderr], ["exit", 1])
    mark_login_failed(engine_home)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _Person(ANSWERED))

    assert str(raised.value) == f"the sign-in process ended (1){tail}"
    assert login_failed_stands(engine_home)


@pytest.mark.parametrize(("stderr", "tail"), TAILS)
def test_a_process_that_waits_on_after_the_code_is_ended(
    engine_home: Path, tmp_path: Path, stderr: str, tail: str
) -> None:
    binary = write_claude(tmp_path, PLAIN, ["read"], ["err", stderr], FOREVER)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _Person(ANSWERED), SHORT)

    assert str(raised.value) == (
        f"the sign-in process did not end within TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS (2){tail}"
    )
    assert process_has_ended(read_record(tmp_path)["pid"])


@pytest.mark.parametrize("outcome", [ANSWERED, EXPIRED, WITHDRAWN])
@pytest.mark.parametrize(("stderr", "tail"), TAILS)
def test_a_process_that_ended_while_the_question_was_open_is_the_cause_at_every_outcome(
    engine_home: Path, tmp_path: Path, outcome: AnswerFrame, stderr: str, tail: str
) -> None:
    binary = write_claude(tmp_path, PLAIN, ["err", stderr], ["exit", 5])

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _Person(outcome, until=lambda: process_has_ended(read_record(tmp_path)["pid"])))

    assert str(raised.value) == f"the sign-in process ended before the code arrived (5){tail}"


def test_an_exit_0_while_the_question_was_open_clears_the_failure(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(tmp_path, PLAIN, ["exit", 0])
    mark_login_failed(engine_home)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _Person(ANSWERED, until=lambda: process_has_ended(read_record(tmp_path)["pid"])))

    assert str(raised.value) == "the sign-in process ended before the code arrived (0)"
    assert not login_failed_stands(engine_home)


def test_a_code_the_process_no_longer_reads_did_not_arrive(engine_home: Path, tmp_path: Path) -> None:
    closed = tmp_path / "closed"
    binary = write_claude(tmp_path, ["close_stdin"], PLAIN, ["sleep", 1], ["exit", 6])

    class _LatePerson(_Person):
        async def __call__(self, question: str, answer_format: str) -> AnswerFrame:
            await asyncio.sleep(0.2)
            closed.touch()
            return await super().__call__(question, answer_format)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _LatePerson(ANSWERED))

    assert closed.exists()
    assert str(raised.value) == "the sign-in process ended before the code arrived (6)"


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (EXPIRED, "nobody answered before the question expired"),
        (WITHDRAWN, "the sign-in was withdrawn (cancelled)"),
    ],
)
def test_a_question_nobody_answered_ends_the_process_without_its_stderr(
    engine_home: Path, tmp_path: Path, outcome: AnswerFrame, message: str
) -> None:
    binary = write_claude(tmp_path, ["err", "a warning\n"], PLAIN, FOREVER)

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _Person(outcome))

    assert str(raised.value) == message
    assert process_has_ended(read_record(tmp_path)["pid"])


def test_a_question_that_cannot_be_put_ends_the_process_and_raises_as_it_is(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(tmp_path, PLAIN, FOREVER)
    failure = RuntimeError("no relay")

    with pytest.raises(RuntimeError) as raised:
        _sign_in(engine_home, binary, _Person(failure))

    assert raised.value is failure
    assert process_has_ended(read_record(tmp_path)["pid"])


def test_a_cancelled_sign_in_ends_the_process(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(tmp_path, PLAIN, FOREVER)
    person = _Person(ANSWERED, until=lambda: False)

    async def cancel_once_asked() -> None:
        task = asyncio.create_task(sign_in(engine_home, binary, person, AMPLE, 2))
        await until(lambda: person.asked)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_once_asked())

    assert process_has_ended(read_record(tmp_path)["pid"])


def test_a_child_that_keeps_the_pipes_open_holds_back_no_exit(engine_home: Path, tmp_path: Path) -> None:
    binary = write_claude(tmp_path, PLAIN, ["leave_child"], ["read"], ["err", "refused\n"], ["exit", 7])

    with pytest.raises(SignInError) as raised:
        _sign_in(engine_home, binary, _Person(ANSWERED), SHORT)

    assert str(raised.value) == "the sign-in process ended (7): refused"


# --- The failure's text and its record ------------------------------------------------------


@pytest.mark.parametrize("tail", ["", "\n", "  \n \n"])
def test_a_tail_with_no_text_leaves_the_cause_alone(tail: str) -> None:
    assert failure_message("the cause", tail) == "the cause"


def test_the_failure_record_is_a_file_that_is_set_and_cleared(engine_home: Path) -> None:
    assert not login_failed_stands(engine_home)
    mark_login_failed(engine_home)
    mark_login_failed(engine_home)
    assert os.listdir(engine_home) == ["login-failed"]
    assert login_failed_stands(engine_home)
    clear_login_failed(engine_home)
    clear_login_failed(engine_home)
    assert not login_failed_stands(engine_home)
