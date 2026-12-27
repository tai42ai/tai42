"""The engine's shutdown and ``settle``: the steps in their order, what each failure leaves, and every answer."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.codec import read_up_frame
from tai42_agents.claude_code.engine.delivery import Delivery
from tai42_agents.claude_code.engine.life import LOCK_NAME
from tai42_agents.claude_code.engine.protocol import (
    AckFrame,
    AskFrame,
    AttachFrame,
    CallFrame,
    DescribeFrame,
    EngineTurnFrame,
    FiguresFrame,
    FrameError,
    HelloFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TurnDoneFrame,
    UpFrame,
)
from tai42_agents.claude_code.engine.shutdown import Shutdown, settle

from ._fetch_nothing import fetch_nothing
from ._refused_removal import refuse_to_remove
from ._waits import DEADLINE_SECONDS, let_run

HELLO = HelloFrame(engine_id="life-1", sdk_version="0.2.187", state="idle", unanswered=[])
NOT_REDACTED = FrameError(
    code="transcript_redaction_failed", message="PermissionError: refused at /home/.claude/projects/1.jsonl"
)
STEPS = ["end_acts", "disconnect", "end_turn", "redact_owed"]


@pytest.fixture
def engine_home(tmp_path: Path) -> Path:
    """A home whose life placed a variable and a key file."""
    key_files = tmp_path / "creds" / "key-files"
    key_files.mkdir(parents=True)
    (tmp_path / "creds" / "A_TOKEN").write_text("a-secret")
    (key_files / "A_KEY").write_text("a-key")
    return tmp_path


class _Engine:
    """What stands around the shutdown: each step handed to it, and the holder's end of the connection."""

    def __init__(self, engine_home: Path) -> None:
        self.home = engine_home
        self.steps: list[str] = []
        #: The steps that raise.
        self.raising: set[str] = set()
        self.redaction: FrameError | None = None
        #: What the open turn sends as it ends.
        self.turn_ends: Callable[[], object] = lambda: None
        self._written = b""
        self.delivery = Delivery(engine_id="life-1", max_body_bytes=262144, workspace=engine_home)
        self.attach()
        self.shutdown = Shutdown(
            engine_home=engine_home,
            delivery=self.delivery,
            end_acts=self._end_acts,
            disconnect=self._disconnect,
            end_turn=self._end_turn,
            redact_owed=self.redact_owed,
        )

    def attach(self) -> None:
        self._written = b""
        self.delivery.attach(AttachFrame(acknowledged=None, turn=None, asks=[], held=[]))
        self.delivery.present(HELLO, self._write)

    def _write(self, data: bytes) -> None:
        self._written += data

    async def read(self) -> list[UpFrame]:
        """The frames written to the connection there is, after its ``hello``."""
        stream = asyncio.StreamReader()
        stream.feed_data(self._written)
        stream.feed_eof()
        frames: list[UpFrame] = []
        while (frame := await read_up_frame(stream, max_body_bytes=262144, fetch=fetch_nothing)) is not None:
            frames.append(frame)
        assert frames[0] == HELLO
        return frames[1:]

    def take(self, id_: str) -> None:
        frame = ShutdownFrame(id=id_)
        if self.delivery.take(frame):
            self.shutdown.take(frame)

    def _step(self, name: str) -> None:
        self.steps.append(name)
        if name in self.raising:
            raise RuntimeError(f"{name} broke")

    async def _end_acts(self) -> None:
        self._step("end_acts")

    async def _disconnect(self) -> None:
        self._step("disconnect")

    async def _end_turn(self) -> None:
        self._step("end_turn")
        self.turn_ends()

    def redact_owed(self) -> FrameError | None:
        # The values are replaced while the files that hold them still stand.
        assert (self.home / "creds" / "A_TOKEN").exists()
        self._step("redact_owed")
        return self.redaction


def _run(engine_home: Path, scenario: Callable[[_Engine, asyncio.Task[None]], Awaitable[None]]) -> None:
    """Play ``scenario`` against an engine whose shutdown waits for its frame."""

    async def play() -> None:
        engine = _Engine(engine_home)
        running = asyncio.create_task(engine.shutdown.run())
        async with asyncio.timeout(DEADLINE_SECONDS):
            await scenario(engine, running)
        assert running.done()

    asyncio.run(play())


# --- The shutdown ---------------------------------------------------------------------------


def test_a_shutdown_ends_the_engine_in_order_and_leaves_no_credential_file(engine_home: Path) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        await let_run(10)
        assert engine.steps == []

        engine.take("d-1")
        await running

        assert engine.steps == STEPS
        assert await engine.read() == [ShutdownResultFrame(id="d-1", ok=True)]
        assert not (engine_home / "creds").exists()

    _run(engine_home, scenario)


def test_the_open_turns_last_frames_are_acknowledged_before_the_answer(engine_home: Path) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        figures = FiguresFrame(seq=1, turn=4, input_tokens=1, output_tokens=2, cost_usd=None)
        done = TurnDoneFrame(seq=2, turn=4)

        def end_turn() -> None:
            engine.delivery.send(lambda seq: figures)
            engine.delivery.send(lambda seq: done)

        engine.turn_ends = end_turn
        engine.take("d-1")
        await let_run(10)
        assert await engine.read() == [figures, done]

        # The relay ends unread, and the next one is presented both again.
        engine.attach()
        engine.take("d-1")
        await let_run(10)
        assert await engine.read() == [figures, done]
        assert not running.done()

        engine.delivery.acknowledge(AckFrame(seq=2))
        await running
        assert await engine.read() == [figures, done, ShutdownResultFrame(id="d-1", ok=True)]

    _run(engine_home, scenario)


def test_an_unanswered_engine_turn_is_dropped_before_the_turns_end_and_not_waited_for(engine_home: Path) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        engine.delivery.send(lambda seq: EngineTurnFrame(seq=seq, kind=None))
        # A frame still kept as the turn ends would be presented here.
        engine.turn_ends = engine.attach
        engine.take("d-1")
        await running

        assert await engine.read() == [ShutdownResultFrame(id="d-1", ok=True)]

    _run(engine_home, scenario)


def test_a_request_of_the_claude_code_that_ended_is_not_waited_for(engine_home: Path) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        for request in (
            CallFrame(seq=1, turn=4, work_id="w", call_id="c-1", name="lookup", arguments={}),
            DescribeFrame(seq=2, name="lookup"),
            AskFrame(seq=3, turn=4, question="Go on?", answer_format="text"),
        ):
            engine.delivery.send(lambda seq, request=request: request)
        engine.turn_ends = engine.attach
        engine.take("d-1")
        await running

        assert await engine.read() == [ShutdownResultFrame(id="d-1", ok=True)]
        assert not (engine_home / "creds").exists()

    _run(engine_home, scenario)


def test_a_next_holders_shutdown_is_answered_by_the_one_that_runs(engine_home: Path) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        engine.turn_ends = lambda: engine.delivery.send(lambda seq: TurnDoneFrame(seq=seq, turn=4))
        engine.take("lost")
        await let_run(10)
        engine.attach()
        engine.take("next")
        engine.delivery.acknowledge(AckFrame(seq=1))
        await running

        assert engine.steps == STEPS
        assert (await engine.read())[1:] == [
            ShutdownResultFrame(id="lost", ok=True),
            ShutdownResultFrame(id="next", ok=True),
        ]

    _run(engine_home, scenario)


def test_a_failed_redaction_is_answered_and_the_credential_files_are_removed(engine_home: Path) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        engine.redaction = NOT_REDACTED
        engine.take("d-1")
        await running

        assert await engine.read() == [ShutdownResultFrame(id="d-1", errors=[NOT_REDACTED])]
        assert not (engine_home / "creds").exists()

    _run(engine_home, scenario)


def test_both_owed_steps_failures_are_answered_in_the_steps_order(
    engine_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_to_remove(monkeypatch, "A_TOKEN")

    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        engine.redaction = NOT_REDACTED
        engine.take("d-1")
        await running

        not_removed = FrameError(
            code="credential_removal_failed",
            message=f"PermissionError: [Errno 13] Permission denied: 'A_TOKEN' at {engine_home}/creds/A_TOKEN",
        )
        assert await engine.read() == [ShutdownResultFrame(id="d-1", errors=[NOT_REDACTED, not_removed])]

    _run(engine_home, scenario)


@pytest.mark.parametrize("step", STEPS)
def test_what_a_step_raises_ends_the_shutdown_there_unanswered(engine_home: Path, step: str) -> None:
    async def scenario(engine: _Engine, running: asyncio.Task[None]) -> None:
        engine.raising = {step}
        engine.take("d-1")
        with pytest.raises(RuntimeError, match=rf"^{step} broke$"):
            await running

        assert engine.steps == STEPS[: STEPS.index(step) + 1]
        assert await engine.read() == []
        # A Claude Code that may still run keeps its files; a redaction begins once it has ended.
        assert (engine_home / "creds").exists() is (step != "redact_owed")

    _run(engine_home, scenario)


# --- Settle ---------------------------------------------------------------------------------


def test_settle_pays_both_owed_steps_and_says_nothing(engine_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    steps: list[bool] = []

    def redact_owed() -> None:
        steps.append((engine_home / "creds" / "A_TOKEN").exists())

    assert settle(engine_home, redact_owed) == 0

    assert steps == [True]
    assert not (engine_home / "creds").exists()
    assert capsys.readouterr() == ("", "")


def test_settle_on_a_home_that_owes_nothing_ends_well(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert settle(tmp_path, lambda: None) == 0
    assert capsys.readouterr() == ("", "")


def test_settle_removes_the_files_when_the_redaction_failed(
    engine_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert settle(engine_home, lambda: NOT_REDACTED) == 1

    assert not (engine_home / "creds").exists()
    assert capsys.readouterr().err == (
        "transcript_redaction_failed PermissionError: refused at /home/.claude/projects/1.jsonl\n"
    )


def test_settle_names_the_file_it_cannot_remove_removes_the_others_and_pays_the_next_time(
    engine_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.MonkeyPatch.context() as monkeypatch:
        refuse_to_remove(monkeypatch, "A_TOKEN")
        assert settle(engine_home, lambda: NOT_REDACTED) == 1

    assert capsys.readouterr().err == (
        "transcript_redaction_failed PermissionError: refused at /home/.claude/projects/1.jsonl\n"
        "credential_removal_failed PermissionError: [Errno 13] Permission denied: 'A_TOKEN'"
        f" at {engine_home}/creds/A_TOKEN\n"
    )
    assert [path.name for path in (engine_home / "creds").rglob("*")] == ["A_TOKEN"]

    assert settle(engine_home, lambda: None) == 0
    assert not (engine_home / "creds").exists()


def test_settle_names_what_stands_in_the_directorys_place(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    creds = tmp_path / "creds"
    creds.write_text("a file")

    assert settle(tmp_path, lambda: None) == 1

    assert capsys.readouterr().err == (
        f"credential_removal_failed NotADirectoryError: [Errno 20] Not a directory: '{creds}' at {creds}\n"
    )


def test_what_the_redaction_raises_is_raised_by_settle_once_the_files_are_removed(engine_home: Path) -> None:
    def redact_owed() -> None:
        raise RuntimeError("the redaction broke")

    with pytest.raises(RuntimeError, match=r"^the redaction broke$"):
        settle(engine_home, redact_owed)

    assert not (engine_home / "creds").exists()


def test_settle_raises_and_pays_neither_step_where_the_lock_cannot_be_opened(engine_home: Path) -> None:
    (engine_home / LOCK_NAME).symlink_to(engine_home / "absent" / LOCK_NAME)

    def redact_owed() -> None:
        raise AssertionError("the redaction ran")

    with pytest.raises(FileNotFoundError, match=re.escape(LOCK_NAME)):
        settle(engine_home, redact_owed)

    assert (engine_home / "creds" / "A_TOKEN").exists()
