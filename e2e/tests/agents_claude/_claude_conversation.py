"""Shared helpers of the ``claude_code`` fork and rewind sets: a session whose engine keeps its conversation, the
turns it runs, what the conversation holds on a home, and the acts' refusals with their texts."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import SESSION_DEADLINE, event, event_names, events_named, input_reply, state
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.scripted_engine.conversing import CREDENTIALS_READ_FILE, OPEN_A_TURN_FILE
from tai42_e2e_fixtures.scripted_engine.wire import conversation_files, rewind_record, turns_ledger

from ._claude_support import CLAUDE_CODE, ENGINE_SCRIPTS, claude_acts, claude_session, engine_home, play, signed_in

#: A template's settings that keep a checkpoint of each file Claude Code changes.
CHECKPOINTS: Final = {"file_checkpointing": {"enabled": True}}

#: A template's settings whose ``SessionStart`` hook adds an entry before a conversation's first message.
SESSION_START_HOOK: Final = {
    "settings": {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}}
}

#: The refusal of the point before a turn the conversation holds no message of.
NO_POINT: Final = (
    "turn {} has no point in the engine's conversation: the conversation was cleared since, or Claude Code showed the "
    "kind no message of it; name another turn"
)

#: The refusal of the point before a turn behind a compaction.
COMPACTED: Final = (
    "turn {} has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only its "
    "summary, or its message was never answered; name another turn"
)

#: The refusal of a rewind while the engine runs a turn of its own.
RUNNING: Final = "the engine is running a turn of its own: rewind once it ends"


async def conversing(
    stack: TaiStack, uniq: Callable[[str], str], script: str = "converses.py", **fields: Any
) -> tuple[ApiClient, str]:
    """A person and their opened session of a fresh template of the kind, ``fields`` the template's, its engines
    playing ``script``."""
    api = await signed_in(stack, uniq)
    play(stack, ENGINE_SCRIPTS / script)
    return api, await claude_session(api, uniq, **fields)


async def said(api: ApiClient, session_id: str, *texts: str) -> None:
    """Run a turn of each text, in order, each answered ``reply to <its text>``."""
    for text in texts:
        assert await input_reply(api, session_id, text) == f"reply to {text}"


async def ran_to_end(api: ApiClient, session_id: str, text: str) -> None:
    """Run a turn of ``text`` to its end, whatever it answers, and the session idle after it."""
    turns = (await event_names(api, session_id)).count("turn.started")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": text})
    await event(api, session_id, "turn.ended", count=turns + 1)
    await state(api, session_id, "idle")


async def new_engine_life(api: ApiClient, session_id: str, **fields: Any) -> None:
    """End the life of the session's engine and start the next: a move to a new version of its template of the kind,
    ``fields`` the version's."""
    agent = (await api.get(f"/api/sessions/{session_id}"))["agent"]
    moves = (await event_names(api, session_id)).count("session.agent_version")
    await api.post(f"/api/agents/{agent}/versions", json={"kind": CLAUDE_CODE, "keep_running": True, **fields})
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version", count=moves + 1)


async def engine_died(api: ApiClient, session_id: str) -> None:
    """Return once the session's engine was found gone and the session is idle again."""
    await coded_error(api, session_id, "engine_gone")
    await state(api, session_id, "idle")


async def coded_error(api: ApiClient, session_id: str, code: str, *, count: int = 1) -> dict[str, Any]:
    """The ``count``-th ``error`` of the session's log with ``code``, waited for."""

    async def logged() -> dict[str, Any] | None:
        coded = [frame for frame in await events_named(api, session_id, "error") if frame["data"]["code"] == code]
        return coded[count - 1] if len(coded) >= count else None

    return await wait_for_async(
        logged, deadline=SESSION_DEADLINE, message=f"session {session_id} never logged {count} error {code}"
    )


async def rewind_refused(api: ApiClient, session_id: str, turn: int, *, count: int = 1) -> str:
    """Rewind the session to before ``turn``, its ``count``-th refused rewind; the refusal's text."""
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": turn})
    refused = await coded_error(api, session_id, "rewind_refused", count=count)
    assert refused["turn"] == 0
    return str(refused["data"]["message"])


async def fork_refused(api: ApiClient, source: str, turn: int) -> str:
    """Fork ``source`` before ``turn``, which the kind refuses: the new session failed and the source told, under one
    code; the refusal's text."""
    fork = str((await api.post(f"/api/sessions/{source}/fork", json={"turn": turn}))["id"])
    failed = await event(api, fork, "session.failed")
    refused = await coded_error(api, source, "fork_failed")
    assert failed["data"] == refused["data"]
    assert "session.forked" not in await event_names(api, source)
    return str(failed["data"]["message"])


def kept_conversation(home: Path) -> str | None:
    """The id of the conversation the engine of ``home`` goes on with; ``None`` where it has none."""
    stored = home / conversation_files.CONVERSATION_ID_FILE
    return stored.read_text(encoding="utf-8").strip() if stored.exists() else None


def transcripts(home: Path) -> list[Path]:
    """Every transcript Claude Code keeps on the home of the engine's ``home``."""
    projects = conversation_files.projects_directory(home.parent / conversation_files.CLAUDE_CODE_DIRECTORY)
    return sorted(projects.glob("*/*.jsonl"))


def transcript(home: Path, conversation_id: str) -> Path:
    """The one transcript of the conversation ``conversation_id`` on the home of the engine's ``home``."""
    name = conversation_files.transcript_name(conversation_id)
    (found,) = [path for path in transcripts(home) if path.name == name]
    return found


def entries(path: Path) -> list[dict[str, Any]]:
    """The entries of the transcript ``path``, in order."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def told(entry: dict[str, Any]) -> str:
    """What an entry says: a message's text, an attachment's prompt or kind, or an entry's subtype."""
    if entry["type"] == "attachment":
        return str(entry["attachment"].get("prompt", entry["attachment"]["type"]))
    if "message" not in entry:
        return str(entry["subtype"])
    content = entry["message"]["content"]
    return content if isinstance(content, str) else content[0]["text"]


def conversation(home: Path) -> list[str]:
    """What each entry of the conversation the engine of ``home`` goes on with says, in order."""
    conversation_id = kept_conversation(home)
    assert conversation_id is not None
    return [told(entry) for entry in entries(transcript(home, conversation_id))]


def copied(stack: TaiStack, fork: str) -> list[str]:
    """What each entry the fork ``fork`` was given of its source's conversation says; none where nothing was."""
    home = engine_home(stack, fork)
    conversation_id = kept_conversation(home)
    if conversation_id is None:
        assert transcripts(home) == []
        return []
    return [told(entry) for entry in entries(transcript(home, conversation_id)) if "forkedFrom" in entry]


def connects(home: Path) -> list[dict[str, Any]]:
    """Where each connect of Claude Code on the engine's ``home`` went on from, in order."""
    return [act["connect"] for act in claude_acts(home) if "connect" in act]


def acts_named(home: Path) -> list[str]:
    """The name of each act of Claude Code on the engine's ``home``, in order."""
    return [name for act in claude_acts(home) for name in act]


def ledger(home: Path) -> list[str]:
    """The lines of the engine's ledger of turns on ``home``; none where it has none."""
    return [str(line) for line in turns_ledger.TurnsLedger(home).read().lines]


def recorded_rewind(home: Path) -> rewind_record.RecordedRewind | None:
    """The engine's record of the last rewind on ``home``; ``None`` where it has none."""
    return rewind_record.RewindRecord(home).read()


def credentials_read(home: Path) -> list[str]:
    """The id of each ``credentials`` frame the engines of ``home`` read, in order."""
    read = home / CREDENTIALS_READ_FILE
    return read.read_text(encoding="utf-8").splitlines() if read.exists() else []


def tell_to_open_a_turn(home: Path) -> None:
    """Tell the engine of ``home`` to ask for the turn it holds back."""
    (home / OPEN_A_TURN_FILE).touch()
