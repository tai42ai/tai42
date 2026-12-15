"""Each script the ``claude_code`` set has its engine play, started as the fake sandbox starts it: what its start
answers and what its engine does."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from tai42_e2e_fixtures.scripted_engine.left_on_home import (
    leave_endless_placed_values,
    leave_irremovable_credentials,
    leave_unwritable_transcript,
)
from tai42_e2e_fixtures.scripted_engine.wire import credentials, error_codes, placed_values, protocol
from tai42_e2e_fixtures.scripted_engine.written_down import written_down

from ._engine_home import EngineHome, start_frame, start_input

_SCRIPTS = Path(__file__).parents[1] / "agents_claude" / "engine_scripts"
#: How long a case waits for what a script writes down.
_DEADLINE = 20


async def _shutdown_errors(home: EngineHome) -> object:
    """The errors the engine answers a shutdown with, once its process has ended."""
    relay = await home.attach()
    await relay.send(protocol.ShutdownFrame(id="end"))
    result = await relay.read_a(protocol.ShutdownResultFrame)
    await home.wait_until_free()
    return result.errors


async def test_the_engine_that_stays_up_writes_each_start_and_removes_its_credentials_at_its_end(
    home: EngineHome,
) -> None:
    home.play_script(_SCRIPTS / "stays_up.py")
    for _ in range(2):
        assert await home.start() == (0, "")
        await home.wait_until_there(f"{credentials.CREDENTIALS_DIRECTORY}/ANTHROPIC_API_KEY")
        assert await _shutdown_errors(home) is protocol.ABSENT
        assert not (home.path / credentials.CREDENTIALS_DIRECTORY).exists()
    first, second = [json.loads(line) for line in (home.path / "starts").read_text().splitlines()]
    assert first["options"] == second["options"] == {"model": "acme"}
    assert first["remote_control"] is second["remote_control"] is None
    assert first["engine_id"] != second["engine_id"]


async def test_the_engine_that_dies_fails_its_start_at_once(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "dies_before_listening.py")
    code, stderr = await home.start()
    assert code != 0
    assert stderr.strip() == "the engine's daemon ended before it listened"
    await home.wait_until_free()


async def test_the_engine_that_never_listens_holds_its_start(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "never_listens.py")
    starting = await home.spawn("start")
    assert starting.stdin is not None
    starting.stdin.write(start_input())
    starting.stdin.write_eof()
    await home.wait_until_there("engine.lock")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(starting.wait(), timeout=1)
    assert not home.is_free()


async def test_the_engine_on_another_sdk_says_so(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "runs_another_sdk.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    assert relay.hello is not None
    assert relay.hello.sdk_version == "0.0.1"


async def test_the_engine_that_cannot_redact_fails_that_step_of_its_shutdown(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "cannot_redact.py")
    assert await home.start() == (0, "")
    transcript = home.path.parent / ".claude" / "projects" / "kept.jsonl"
    assert await _shutdown_errors(home) == [
        protocol.FrameError(
            code=error_codes.ErrorCode.TRANSCRIPT_REDACTION_FAILED,
            message=f"IsADirectoryError: [Errno 21] Is a directory: '{transcript}.redacting' at {transcript}",
        )
    ]


async def test_the_engine_that_cannot_remove_its_credentials_fails_that_step_of_its_shutdown(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "cannot_remove_credentials.py")
    assert await home.start() == (0, "")
    assert await _shutdown_errors(home) == [
        protocol.FrameError(
            code=error_codes.ErrorCode.CREDENTIAL_REMOVAL_FAILED,
            message="NotADirectoryError: [Errno 20] Not a directory: 'creds' at creds",
        )
    ]


async def test_the_engine_that_never_ends_answers_no_shutdown_and_leaves_its_secrets(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "never_ends.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    await relay.send(protocol.ShutdownFrame(id="end"))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(relay.read(), timeout=1)
    assert not home.is_free()
    assert [
        (home.path / name).exists()
        for name in (f"{credentials.CREDENTIALS_DIRECTORY}/ANTHROPIC_API_KEY", placed_values.PLACED_VALUES_FILE)
    ] == [True, True]


async def test_the_engine_that_answers_and_never_ends_stays_up_after_its_answer(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "answers_and_never_ends.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    await relay.send(protocol.ShutdownFrame(id="end"))
    result = await relay.read_a(protocol.ShutdownResultFrame)
    assert result.errors == [
        protocol.FrameError(
            code=error_codes.ErrorCode.CREDENTIAL_REMOVAL_FAILED, message="PermissionError: not permitted at creds/acme"
        )
    ]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(relay.read(), timeout=1)
    assert not home.is_free()


async def test_the_engine_that_asks_a_turn_at_its_first_shutdown_holds_it_until_released_and_a_later_life_does_not(
    home: EngineHome,
) -> None:
    home.play_script(_SCRIPTS / "asks_a_turn_at_its_first_shutdown.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    await relay.send(protocol.ShutdownFrame(id="end"))
    asked = await relay.read_a(protocol.EngineTurnFrame)
    assert asked.kind == "channel"
    assert relay.hello is not None
    assert await written_down(home.path, "asked", 1, deadline=_DEADLINE) == [{"engine_id": relay.hello.engine_id}]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(relay.read(), timeout=1)
    assert not home.is_free()

    (home.path / "released").write_text("released", encoding="utf-8")
    assert (await relay.read_a(protocol.ShutdownResultFrame)).errors is protocol.ABSENT
    await home.wait_until_free()
    assert await home.start() == (0, "")
    assert await _shutdown_errors(home) is protocol.ABSENT
    assert len((home.path / "asked").read_text(encoding="utf-8").splitlines()) == 1


async def test_settle_on_a_home_whose_credentials_cannot_be_removed_names_that_step(home: EngineHome) -> None:
    leave_irremovable_credentials(home.path)
    assert await home.run("settle") == (
        1,
        "credential_removal_failed NotADirectoryError: [Errno 20] Not a directory: 'creds' at creds\n",
    )


async def test_settle_pays_an_owed_redaction_once_what_kept_it_from_its_end_is_gone(home: EngineHome) -> None:
    transcript, in_the_way = leave_unwritable_transcript(home.path)
    leave_irremovable_credentials(home.path)
    failed = (
        f"transcript_redaction_failed IsADirectoryError: [Errno 21] Is a directory: '{in_the_way}' at {transcript}\n"
        "credential_removal_failed NotADirectoryError: [Errno 20] Not a directory: 'creds' at creds\n"
    )
    assert await home.run("settle") == (1, failed)
    assert await home.run("settle") == (1, failed)
    in_the_way.rmdir()
    (home.path / credentials.CREDENTIALS_DIRECTORY).unlink()
    assert await home.run("settle") == (0, "")
    assert transcript.read_text() == "[REDACTED]"
    assert not (home.path / placed_values.PLACED_VALUES_FILE).exists()


async def test_settle_on_a_home_whose_record_is_never_written_does_not_end(home: EngineHome) -> None:
    leave_endless_placed_values(home.path)
    settling = await home.spawn("settle")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(settling.wait(), timeout=1)


def _input_turn(turn: int, steps: Mapping[str, object]) -> protocol.TurnFrame:
    """A turn whose text names the steps ``plays_each_input.py`` plays."""
    text = protocol.TurnInput(text=json.dumps(steps), attachments=[], unseen=[])
    return protocol.TurnFrame(id=f"turn-{turn}", turn=turn, input=text, reach=[])


async def test_the_engine_that_plays_each_input_sends_the_turn_s_frames_then_the_steps_after_its_end(
    home: EngineHome,
) -> None:
    home.play_script(_SCRIPTS / "plays_each_input.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    steps = {
        "turn": [
            {"event": "message.final", "data": {"text": "done"}},
            {"figures": {"input_tokens": 3, "output_tokens": 4, "cost_usd": 0.5}},
        ],
        "after": [{"fail": "relay_killed", "message": "the relay was killed"}],
    }
    await relay.send(_input_turn(1, steps))
    assert await relay.read_a(protocol.TakenFrame) == protocol.TakenFrame(id="turn-1")
    event = await relay.read_a(protocol.EventFrame)
    assert (event.turn, event.event) == (1, protocol.EngineEvent(name="message.final", data={"text": "done"}))
    figures = await relay.read_a(protocol.FiguresFrame)
    assert (figures.input_tokens, figures.output_tokens, figures.cost_usd) == (3, 4, 0.5)
    done = await relay.read_a(protocol.TurnDoneFrame)
    await relay.ack(event.seq, done.seq)
    failed = await relay.read_a(protocol.FailFrame)
    assert (failed.code, failed.message) == ("relay_killed", "the relay was killed")
    assert relay.hello is not None
    (written,) = await written_down(home.path, "turns", 1, deadline=_DEADLINE)
    assert written == {
        "engine_id": relay.hello.engine_id,
        "frame": {
            "id": "turn-1",
            "turn": 1,
            "input": {"text": json.dumps(steps), "attachments": [], "unseen": []},
            "reach": [],
        },
    }


async def test_the_engine_that_plays_each_input_writes_down_each_request_s_end_and_each_engine_turn_s_answer(
    home: EngineHome,
) -> None:
    home.play_script(_SCRIPTS / "plays_each_input.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    steps = {"turn": [{"describe": "acme_echo"}], "after": [{"engine_turn": "peer"}]}
    await relay.send(_input_turn(1, steps))
    await relay.read_a(protocol.TakenFrame)
    described = await relay.read_a(protocol.DescribeFrame)
    await relay.send(protocol.DescribeResultFrame(name="acme_echo", error="no tool acme_echo"))
    done = await relay.read_a(protocol.TurnDoneFrame)
    await relay.ack(done.seq)
    asked = await relay.read_a(protocol.EngineTurnFrame)
    assert asked.kind == "peer"
    await relay.send(protocol.TurnOpenedFrame(seq=asked.seq, error="a turn is running"))
    assert described.name == "acme_echo"
    assert relay.hello is not None
    engine_id = relay.hello.engine_id
    assert await written_down(home.path, "requests", 1, deadline=_DEADLINE) == [
        {"engine_id": engine_id, "describe": {"name": "acme_echo", "error": "no tool acme_echo"}}
    ]
    assert await written_down(home.path, "engine-turns", 1, deadline=_DEADLINE) == [
        {"engine_id": engine_id, "seq": asked.seq, "error": "a turn is running"}
    ]


async def test_the_engine_that_plays_each_input_writes_down_each_credentials_frame_with_the_files_it_found(
    home: EngineHome,
) -> None:
    home.play_script(_SCRIPTS / "plays_each_input.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    (home.path / credentials.CREDENTIALS_DIRECTORY).mkdir(exist_ok=True)
    (home.path / credentials.CREDENTIALS_DIRECTORY / "ANTHROPIC_API_KEY").write_text("acme", encoding="utf-8")
    signin = protocol.ConnectionSignin(way="api_key", label="API key")
    await relay.send(protocol.CredentialsFrame(id="creds-1", signin=signin, secret=["ANTHROPIC_API_KEY"], options={}))
    assert await relay.read_a(protocol.TakenFrame) == protocol.TakenFrame(id="creds-1")
    assert relay.hello is not None
    assert await written_down(home.path, "credentials", 1, deadline=_DEADLINE) == [
        {
            "engine_id": relay.hello.engine_id,
            "frame": {
                "id": "creds-1",
                "signin": {"way": "api_key", "label": "API key"},
                "secret": ["ANTHROPIC_API_KEY"],
                "options": {},
            },
            "files": {"ANTHROPIC_API_KEY": "acme"},
        }
    ]


async def test_the_engine_that_plays_each_input_ends_with_the_fatal_a_step_names(home: EngineHome) -> None:
    home.play_script(_SCRIPTS / "plays_each_input.py")
    assert await home.start() == (0, "")
    relay = await home.attach()
    await relay.send(_input_turn(1, {"turn": [{"fatal": "the vendor's process failed"}]}))
    await relay.read_a(protocol.TakenFrame)
    fatal = await relay.read_a(protocol.FatalFrame)
    assert fatal.message.startswith("RuntimeError: the vendor's process failed")
    await home.wait_until_free()


@pytest.mark.parametrize("scrub", [True, False])
async def test_the_engine_that_plays_each_input_keeps_the_secret_values_and_redacts_them_at_its_shutdown_when_asked(
    home: EngineHome, scrub: bool
) -> None:
    home.play_script(_SCRIPTS / "plays_each_input.py")
    assert await home.start(replace(start_frame(), scrub_transcript=scrub)) == (0, "")
    relay = await home.attach()
    (home.path / credentials.CREDENTIALS_DIRECTORY).mkdir(exist_ok=True)
    (home.path / credentials.CREDENTIALS_DIRECTORY / "ANTHROPIC_API_KEY").write_text("acme-secret", encoding="utf-8")
    signin = protocol.ConnectionSignin(way="api_key", label="API key")
    await relay.send(protocol.CredentialsFrame(id="creds-1", signin=signin, secret=["ANTHROPIC_API_KEY"], options={}))
    await relay.read_a(protocol.TakenFrame)
    await written_down(home.path, "credentials", 1, deadline=_DEADLINE)
    await relay.send(_input_turn(1, {"turn": [{"kept": True}]}))
    await relay.read_a(protocol.TakenFrame)
    done = await relay.read_a(protocol.TurnDoneFrame)
    await relay.ack(done.seq)
    (kept,) = await written_down(home.path, "kept", 1, deadline=_DEADLINE)
    store = home.path.parent / str(kept["path"])
    assert json.loads(store.read_text(encoding="utf-8")) == {"ANTHROPIC_API_KEY": "acme-secret"}
    assert (home.path / placed_values.PLACED_VALUES_FILE).exists() is scrub

    await relay.send(protocol.ShutdownFrame(id="end"))
    assert (await relay.read_a(protocol.ShutdownResultFrame)).errors is protocol.ABSENT
    await home.wait_until_free()
    kept_value = "[REDACTED]" if scrub else "acme-secret"
    assert json.loads(store.read_text(encoding="utf-8")) == {"ANTHROPIC_API_KEY": kept_value}
