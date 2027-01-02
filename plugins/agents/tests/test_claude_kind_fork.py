"""The fork on the holder's side: what is run in each session and in what order, and each way it fails."""

from __future__ import annotations

import asyncio
import base64
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from tai42_contract.sandbox import ExecResult, SandboxExecTimeoutError

from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.kind.conversation_commands import ConversationCommandError
from tai42_agents.claude_code.kind.fork import ForkError, fork_conversation
from tai42_agents.claude_code.kind.home import SessionCommandError, SessionHome
from tai42_agents.claude_code.settings import claude_code_settings

from ._session_runtime_fake import HOME_READ, SESSION_HOME, ExecCall, FakeSessionRuntime, FakeSessionSandbox, exited

HOME = SESSION_HOME
ENGINE = ["python3", "-m", "engine.tai_engine"]
COPY_ID = "11111111-1111-4111-8111-111111111111"
LATER_COPY_ID = "22222222-2222-4222-8222-222222222222"
PROJECT = f"{HOME}/.claude/projects/-workspace"
# No multiple of a piece's size, and every byte among them.
COPY = bytes(range(256)) * 3 + b"\n"

WRITE_CODE = ["sh", "-c", f"mkdir -p {HOME}/.tai42/engine && tar -x -C {HOME}/.tai42/engine"]
REMOVE_COPY = ["rm", "-rf", f"{HOME}/.tai42/fork"]
MAKE_DIRECTORY = ["sh", "-c", f"rm -rf {PROJECT} && mkdir -p {PROJECT}"]
APPEND = ["sh", "-c", f"cat >> {PROJECT}/{COPY_ID}.jsonl"]
STORE_ID = ["sh", "-c", f"mkdir -p {HOME}/.tai42 && cat > {HOME}/.tai42/sdk-session-id"]


def ok(stdout: str = "") -> ExecResult:
    return ExecResult(exit_code=0, stdout=stdout, stderr="")


class Source:
    """The source session, its engine's two commands played over ``copy``.

    ``answers`` gives the end of a command in place of the engine's, by the words after the engine's own.
    """

    def __init__(self) -> None:
        self.sandbox = FakeSessionSandbox()
        self.sandbox.on_exec = self._end
        self.copy_id = COPY_ID
        self.copy = COPY
        self.answers: dict[str, Callable[[], ExecResult]] = {}

    def _end(self, call: ExecCall) -> ExecResult:
        if call.argv[:3] != ENGINE:
            return self.answers.get(call.argv[0], ok)()
        command, *arguments = call.argv[3:]
        if command in self.answers:
            return self.answers[command]()
        if command == "fork":
            return ok(f"{self.copy_id} {len(self.copy)} -workspace\n")
        assert command == "fork-read"
        copy_id, offset, length = arguments
        assert copy_id == self.copy_id
        piece = self.copy[int(offset) : int(offset) + int(length)]
        return ok(base64.b64encode(piece).decode() + "\n")

    @property
    def argvs(self) -> list[list[str]]:
        return [call.argv for call in self.sandbox.execs]


class Forked:
    """The new session, whose commands run over a directory of the test's as its home."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.sandbox = FakeSessionSandbox()
        self.sandbox.on_exec = self._run
        self.runtime = FakeSessionRuntime(self.sandbox)

    def _run(self, call: ExecCall) -> ExecResult:
        argv = [word.replace(HOME, str(self.home)) for word in call.argv]
        done = subprocess.run(argv, input=call.stdin, capture_output=True, check=False, timeout=30)
        return ExecResult(exit_code=done.returncode, stdout=done.stdout.decode(), stderr=done.stderr.decode())

    @property
    def argvs(self) -> list[list[str]]:
        return [call.argv for call in self.sandbox.execs]

    @property
    def files(self) -> dict[str, bytes]:
        return {str(path.relative_to(self.home)): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}


pytestmark = pytest.mark.usefixtures("claude_deployment", "_pieces_of_300_bytes")


@pytest.fixture
def _pieces_of_300_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS", "7")
    set_output_bytes(monkeypatch, 401)


def set_output_bytes(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES", str(count))
    claude_code_settings.cache_clear()


@pytest.fixture
def source() -> Source:
    return Source()


@pytest.fixture
def forked(tmp_path: Path) -> Forked:
    home = tmp_path / "home"
    home.mkdir()
    return Forked(home)


def fork(source: Source, forked: Forked, turn: int | None = None) -> None:
    asyncio.run(fork_conversation(forked.runtime, SessionHome(), source.sandbox, turn))


def read_of(offset: int, length: int) -> list[str]:
    return [*ENGINE, "fork-read", COPY_ID, str(offset), str(length)]


# --- The copy carried over ------------------------------------------------------------------


def test_the_copy_is_carried_piece_by_piece_and_its_id_stored(source: Source, forked: Forked) -> None:
    fork(source, forked, 3)
    assert source.argvs == [
        HOME_READ,
        WRITE_CODE,
        [*ENGINE, "fork", "3"],
        read_of(0, 300),
        read_of(300, 300),
        read_of(600, 169),
        REMOVE_COPY,
    ]
    assert forked.argvs == [HOME_READ, MAKE_DIRECTORY, APPEND, APPEND, APPEND, STORE_ID]
    assert forked.files == {
        f".claude/projects/-workspace/{COPY_ID}.jsonl": COPY,
        ".tai42/sdk-session-id": f"{COPY_ID}\n".encode(),
    }


def test_every_command_has_the_settings_deadline_and_the_engines_its_home_and_workspace(
    source: Source, forked: Forked
) -> None:
    fork(source, forked)
    for call in [*source.sandbox.execs, *forked.sandbox.execs]:
        assert call.timeout_seconds == 7
        if call.argv[:3] == ENGINE:
            assert (call.cwd, call.env) == (f"{HOME}/.tai42", {WORKSPACE_VARIABLE: FakeSessionSandbox.root})
        else:
            assert (call.cwd, call.env) == (None, {})


def test_the_new_sessions_home_is_the_one_its_hold_read(source: Source, forked: Forked) -> None:
    home = SessionHome()
    asyncio.run(home.read(forked.sandbox, timeout_seconds=7))
    asyncio.run(fork_conversation(forked.runtime, home, source.sandbox, None))
    assert (forked.sandbox.home_reads, forked.argvs[-1]) == (1, STORE_ID)


def test_with_no_turn_the_conversation_is_copied_as_it_stands(source: Source, forked: Forked) -> None:
    fork(source, forked)
    assert source.argvs[2] == [*ENGINE, "fork", "all"]


def test_the_id_is_stored_once_the_sources_copy_is_removed(source: Source, forked: Forked) -> None:
    stored_at_the_removal: list[bool] = []

    def remove() -> ExecResult:
        stored_at_the_removal.append(STORE_ID in forked.argvs)
        return ok()

    source.answers["rm"] = remove
    fork(source, forked)
    assert stored_at_the_removal == [False]
    assert forked.argvs[-1] == STORE_ID


@pytest.mark.parametrize(("output_bytes", "piece"), [(5, 3), (8, 3), (9, 6), (401, 300)])
def test_a_pieces_base64_is_the_longest_under_the_output_setting(
    source: Source, forked: Forked, monkeypatch: pytest.MonkeyPatch, output_bytes: int, piece: int
) -> None:
    set_output_bytes(monkeypatch, output_bytes)
    source.copy = b"x" * (piece + 1)
    fork(source, forked)
    assert source.argvs[3:5] == [read_of(0, piece), read_of(piece, 1)]
    assert forked.files[f".claude/projects/-workspace/{COPY_ID}.jsonl"] == source.copy


def test_a_copy_of_whole_pieces_asks_for_none_past_its_end(source: Source, forked: Forked) -> None:
    source.copy = b"x" * 600
    fork(source, forked)
    assert source.argvs[3:] == [read_of(0, 300), read_of(300, 300), REMOVE_COPY]


def test_run_again_it_leaves_the_last_copy_alone(source: Source, forked: Forked) -> None:
    fork(source, forked)
    source.copy_id, source.copy = LATER_COPY_ID, b"later\n"
    fork(source, forked)
    assert forked.files == {
        f".claude/projects/-workspace/{LATER_COPY_ID}.jsonl": b"later\n",
        ".tai42/sdk-session-id": f"{LATER_COPY_ID}\n".encode(),
    }


def test_a_transfer_cut_short_is_made_whole_by_the_next_run(source: Source, forked: Forked) -> None:
    reads = iter([ok(base64.b64encode(COPY[:300]).decode()), exited(1, "gone")])
    source.answers["fork-read"] = lambda: next(reads)
    with pytest.raises(ConversationCommandError):
        fork(source, forked)
    assert forked.files == {f".claude/projects/-workspace/{COPY_ID}.jsonl": COPY[:300]}
    del source.answers["fork-read"]
    fork(source, forked)
    assert forked.files[f".claude/projects/-workspace/{COPY_ID}.jsonl"] == COPY


def test_a_directory_with_a_shells_characters_stays_one_path(source: Source, forked: Forked) -> None:
    source.answers["fork"] = lambda: ok(f"{COPY_ID} {len(COPY)} $a;b")
    fork(source, forked)
    assert forked.files[f".claude/projects/$a;b/{COPY_ID}.jsonl"] == COPY


@pytest.mark.parametrize("printed", ["", "\n"])
def test_with_nothing_to_copy_nothing_is_written_in_the_new_session(
    source: Source, forked: Forked, printed: str
) -> None:
    source.answers["fork"] = lambda: ok(printed)
    fork(source, forked, 1)
    assert source.argvs == [HOME_READ, WRITE_CODE, [*ENGINE, "fork", "1"]]
    assert forked.argvs == []


# --- Failures -------------------------------------------------------------------------------


def test_an_output_setting_no_piece_fits_under_is_refused_before_anything_runs(
    source: Source, forked: Forked, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_output_bytes(monkeypatch, 4)
    with pytest.raises(ForkError) as raised:
        fork(source, forked)
    assert str(raised.value) == (
        "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES is 4, under which no piece of a conversation is read; set it to 5 or more"
    )
    assert source.argvs == forked.argvs == []


def test_the_engines_refusal_is_the_forks_text(source: Source, forked: Forked) -> None:
    refusal = "the transcript holds no message of turn 2"
    source.answers["fork"] = lambda: exited(1, f"{refusal}\n")
    with pytest.raises(ForkError) as raised:
        fork(source, forked, 2)
    assert str(raised.value) == refusal
    assert forked.argvs == []


@pytest.mark.parametrize(
    ("exit_code", "stderr", "text"),
    [
        (127, "python3: not found\n", "python3 -m engine.tai_engine fork 2 failed (127): python3: not found"),
        (1, "", "python3 -m engine.tai_engine fork 2 failed (1): "),
    ],
)
def test_any_other_end_of_the_copy_names_its_command(
    source: Source, forked: Forked, exit_code: int, stderr: str, text: str
) -> None:
    source.answers["fork"] = lambda: exited(exit_code, stderr)
    with pytest.raises(ConversationCommandError) as raised:
        fork(source, forked, 2)
    assert str(raised.value) == text


@pytest.mark.parametrize(
    "line",
    [f"{COPY_ID} 769", f"{COPY_ID} many -workspace", f"{COPY_ID} 0 -workspace", f"{COPY_ID} 769 -workspace more"],
)
def test_a_line_that_names_no_copy_is_refused(source: Source, forked: Forked, line: str) -> None:
    source.answers["fork"] = lambda: ok(f"{line}\n")
    with pytest.raises(ConversationCommandError) as raised:
        fork(source, forked)
    assert str(raised.value) == f"the engine's fork printed '{line}'"
    assert forked.argvs == []


def test_a_piece_the_sandbox_cut_is_refused(source: Source, forked: Forked) -> None:
    source.answers["fork-read"] = lambda: ExecResult(
        exit_code=-9, stdout="AAAA", stderr="", output_truncated=True, output_bytes_dropped=9
    )
    with pytest.raises(ConversationCommandError) as raised:
        fork(source, forked)
    assert str(raised.value) == (
        f"the output of python3 -m engine.tai_engine fork-read {COPY_ID} 0 300 passed the sandbox exec bound; set "
        "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES under TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
    )
    assert forked.argvs == [HOME_READ, MAKE_DIRECTORY]


@pytest.mark.parametrize(
    ("printed", "text"),
    [
        (base64.b64encode(b"x" * 299).decode(), "holds 299 bytes of 300"),
        (base64.b64encode(b"x" * 303).decode(), "holds 303 bytes of 300"),
        (base64.b64encode(b"x").decode(), "holds 1 byte of 300"),
        ("", "holds 0 bytes of 300"),
        ("AAA", "is not base64: Incorrect padding"),
        ("é", "is not base64: string argument should contain only ASCII characters"),
    ],
)
def test_a_piece_that_is_not_the_one_asked_for_is_refused(
    source: Source, forked: Forked, printed: str, text: str
) -> None:
    source.answers["fork-read"] = lambda: ok(printed)
    with pytest.raises(ForkError) as raised:
        fork(source, forked)
    assert str(raised.value) == f"the piece of the conversation's copy at byte 0 {text}"
    assert forked.argvs == [HOME_READ, MAKE_DIRECTORY]


@pytest.mark.parametrize(
    ("failing", "command"),
    [
        ("sh", f"sh -c '{WRITE_CODE[2]}'"),
        ("rm", f"rm -rf {HOME}/.tai42/fork"),
    ],
)
def test_a_write_in_the_source_that_fails_fails_the_fork(
    source: Source, forked: Forked, failing: str, command: str
) -> None:
    source.answers[failing] = lambda: exited(2, "Read-only file system\n")
    with pytest.raises(SessionCommandError) as raised:
        fork(source, forked)
    assert str(raised.value) == f"{command} failed (2): Read-only file system"
    assert STORE_ID not in forked.argvs


@pytest.mark.parametrize("failing", [MAKE_DIRECTORY, APPEND, STORE_ID])
def test_a_write_in_the_new_session_that_fails_fails_the_fork(
    source: Source, forked: Forked, failing: list[str]
) -> None:
    def _end(call: ExecCall) -> ExecResult:
        return exited(1, "No space left on device") if call.argv == failing else ok()

    forked.sandbox.on_exec = _end
    with pytest.raises(SessionCommandError) as raised:
        fork(source, forked)
    assert str(raised.value) == f"sh -c '{failing[2]}' failed (1): No space left on device"
    assert forked.argvs[-1] == failing


@pytest.mark.parametrize("command", ["fork", "fork-read"])
def test_the_sandboxs_own_failure_raises_as_it_is(source: Source, forked: Forked, command: str) -> None:
    error = SandboxExecTimeoutError(timeout_seconds=7, stdout_len=0, stderr_len=0)

    def _past_its_deadline() -> ExecResult:
        raise error

    source.answers[command] = _past_its_deadline
    with pytest.raises(SandboxExecTimeoutError) as raised:
        fork(source, forked)
    assert raised.value is error
