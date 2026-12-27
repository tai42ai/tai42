"""The commands on a session's conversation, as the session runs them: what each prints, and how it fails."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.codec import write_down_frame
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE

from ._engine_conversation import SECRET, Session, lines, owe_what_cannot_be_redacted, write
from ._engine_home import EngineHome, ended, start_daemon, start_frame
from ._session_home import enter_session_home
from ._waits import DEADLINE_SECONDS

#: The session's workspace the commands are given; a fork reads only its name.
_WORKSPACE = Path("/session-workspace")


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    enter_session_home(tmp_path, monkeypatch)
    monkeypatch.setenv(WORKSPACE_VARIABLE, str(_WORKSPACE))
    return tmp_path


@pytest.fixture
def engine(home: Path) -> Iterator[EngineHome]:
    engine = EngineHome(Path.cwd(), entry="engine.tai_engine")
    yield engine
    engine.end()


def printed(engine: EngineHome, command: str, *arguments: str) -> tuple[int, str, str]:
    """The exit status, the stdout and the stderr of a command that ends by itself."""
    process = engine.run(command, *arguments)
    stdout, stderr = process.communicate(timeout=DEADLINE_SECONDS)
    return process.returncode, stdout.decode(), stderr.decode()


@pytest.fixture
def session() -> Session:
    """The conversation where the commands look for it: in the project of a session."""
    return Session(_WORKSPACE)


# --- The redaction an ended life owes -------------------------------------------------------


def test_a_start_redacts_what_an_ended_life_left_owed(engine: EngineHome, session: Session) -> None:
    session.script.user(f"it is {SECRET}")
    write("placed-values", f'"{SECRET}"')
    # This start's own flag is off.
    start_daemon(engine)
    assert SECRET not in session.script.path.read_text()
    assert not Path("placed-values").exists()


def test_a_start_that_cannot_redact_is_refused_with_the_way_out(engine: EngineHome, home: Path) -> None:
    failure = owe_what_cannot_be_redacted(home)
    assert ended(engine.begin_start(write_down_frame(start_frame()))) == (
        1,
        f"the engine cannot start until the kept transcript is redacted: {failure}; "
        "closing the session removes its disks\n",
    )
    assert lines("placed-values") == [f'"{SECRET}"']


def test_settle_redacts_what_an_ended_life_left_owed(engine: EngineHome, session: Session) -> None:
    session.script.user(f"it is {SECRET}")
    write("placed-values", f'"{SECRET}"')
    assert printed(engine, "settle") == (0, "", "")
    assert SECRET not in session.script.path.read_text()


def test_settle_says_what_it_could_not_redact(engine: EngineHome, home: Path) -> None:
    failure = owe_what_cannot_be_redacted(home)
    assert printed(engine, "settle") == (1, "", f"transcript_redaction_failed {failure}\n")


# --- The fork and the rewind ----------------------------------------------------------------


@pytest.mark.parametrize("point", ["all", "2"])
def test_a_fork_is_printed_as_its_line_and_read_in_pieces(engine: EngineHome, session: Session, point: str) -> None:
    status, line, errors = printed(engine, "fork", point)
    assert (status, errors) == (0, "")
    copy_id, size, directory = line.removesuffix("\n").split(" ")
    assert directory == "-session-workspace"

    middle = int(size) // 2
    copy = b""
    for offset, length in ((0, middle), (middle, int(size) - middle)):
        status, piece, errors = printed(engine, "fork-read", copy_id, str(offset), str(length))
        assert (status, errors) == (0, "")
        copy += base64.b64decode(piece.removesuffix("\n"), validate=True)

    assert len(copy) == int(size)
    entries = [json.loads(entry) for entry in copy.decode().splitlines()]
    copied = [entry["forkedFrom"]["messageUuid"] for entry in entries if "forkedFrom" in entry]
    whole = [session.first, session.first_end, session.second, session.second_end]
    assert copied == (whole if point == "all" else whole[:2])


def test_a_fork_of_no_conversation_prints_nothing(engine: EngineHome) -> None:
    assert printed(engine, "fork", "all") == (0, "", "")


def test_a_fork_before_a_turn_with_no_message_says_so_alone(engine: EngineHome, session: Session) -> None:
    write("turns", "1 a-message")
    assert printed(engine, "fork", "1") == (1, "", "the transcript holds no message of turn 1\n")


def test_a_fork_whose_placed_values_do_not_read_says_so(engine: EngineHome, session: Session) -> None:
    write("placed-values", "1")
    assert printed(engine, "fork", "all") == (1, "", "ValueError: a line is no JSON string at placed-values\n")


@pytest.mark.parametrize(
    ("stands", "path"),
    [("fork/projects/-session-workspace", "fork/projects/-session-workspace/an-id.jsonl"), (".", "fork/projects")],
)
def test_a_piece_of_no_copy_says_what_failed(engine: EngineHome, stands: str, path: str) -> None:
    Path(stands).mkdir(parents=True, exist_ok=True)
    status, output, errors = printed(engine, "fork-read", "an-id", "0", "9")
    assert (status, output) == (1, "")
    assert errors == f"FileNotFoundError: [Errno 2] No such file or directory: '{path}'\n"


def test_a_piece_and_the_state_of_a_rewind_are_printed_without_loading_the_sdk(engine: EngineHome) -> None:
    Path("fork/projects/-session-workspace").mkdir(parents=True)
    Path("fork/projects/-session-workspace/an-id.jsonl").write_text("{}")
    engine.withhold_the_sdk()
    assert printed(engine, "fork-read", "an-id", "0", "9") == (0, "e30=\n", "")
    assert printed(engine, "rewind-state", "2") == (0, "none\n", "")
    assert printed(engine, "fork", "all") == (1, "", "ImportError: the Agent SDK is withheld\n")


@pytest.mark.parametrize(
    ("record", "turns", "state"),
    [
        ([], ["2 a-message"], "none"),
        (["2 true 2"], ["2 a-message"], "pending"),
        (["2 true 2", "files"], ["1 another-message"], "done true"),
        (["2 false 2", "files"], [], "done false"),
    ],
)
def test_the_state_of_a_rewind_is_printed(engine: EngineHome, record: list[str], turns: list[str], state: str) -> None:
    write("turns", *turns)
    if record:
        write("last-rewind", *record)
    assert printed(engine, "rewind-state", "2") == (0, f"{state}\n", "")


def test_a_rewind_whose_record_does_not_read_says_so(engine: EngineHome) -> None:
    write("last-rewind", "no record")
    assert printed(engine, "rewind-state", "2") == (1, "", "ValueError: not a record of a rewind: 'no record\\n'\n")
