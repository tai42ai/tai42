"""Shared helpers of the ``claude_code`` fork and rewind sets: a session of the kind and the turns its model is
scripted for, what the model was asked, what the conversation holds on a home, and the acts made or refused.

The engine and Claude Code run as they ship; the model's replies are the stack's ``llm_stub``'s.
"""

from __future__ import annotations

import signal
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any, Final

from tai42_e2e.claude_code_queue import waits_until_queued
from tai42_e2e.engine_code import conversation_end, conversation_files, rewind_record, turns_ledger
from tai42_e2e.engine_code import transcript as engine_transcript
from tai42_e2e.engine_home_files import engine_lives
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests.sessions import SESSIONS_FAST_WALK_SECONDS, SESSIONS_SHORT_LEASE_SECONDS
from tai42_e2e.session_driving import SESSION_DEADLINE, event, event_names, events_named, input_reply, state
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for, wait_for_async

from ._claude_support import (
    BASH_ALLOWED,
    claude_session,
    content_texts,
    engine_home,
    model_held,
    sent_turn,
    session_workspace,
    signal_claude_code,
    signed_in,
    tool_call,
    transcript_entries,
    turn_ended,
)

#: A template's settings that keep a checkpoint of each file Claude Code changes.
CHECKPOINTS: Final = {"file_checkpointing": {"enabled": True}}

#: A template's settings under which Claude Code writes the workspace's files without asking.
WRITES: Final = {"permission_mode": "acceptEdits"}

#: The line a ``SESSION_START_HOOK`` says.
SESSION_START_SAID: Final = "a session began"

#: A template's settings whose ``SessionStart`` hook says a line as Claude Code begins a conversation.
SESSION_START_HOOK: Final = {
    "settings": {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"echo {SESSION_START_SAID}"}]}]}}
}

#: How the row Claude Code keeps of a ``/clear`` names the command.
CLEAR_COMMAND: Final = "<command-name>/clear</command-name>"

#: Holders whose leases lapse within seconds, taken over by the walk.
SHORT_LEASES: Final = {
    "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
    "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
}

#: The workspace file the writing turns write.
NOTES: Final = "notes.txt"

#: What Claude Code keeps of a compaction's summary.
SUMMARY_TEXT: Final = "a summary"
#: That summary as the model gives it.
SUMMARY: Final = f"<summary>{SUMMARY_TEXT}</summary>"

#: A template's settings under which Claude Code compacts by itself once a reply reports a context near its window.
AUTO_COMPACTING: Final = {"settings": {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"}}}

#: ``AUTO_COMPACTING`` with the shell run unasked and a ``PostToolUse`` hook that prints nothing.
SILENT_HOOK_AUTO_COMPACTING: Final = {
    "settings": {
        **AUTO_COMPACTING["settings"],
        **BASH_ALLOWED["settings"],
        "hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": "true"}]}]},
    }
}

#: The context a reply reports to have Claude Code compact by itself: past the window's threshold.
REPORTED_CONTEXT: Final = {"input_tokens": 170000, "output_tokens": 10}

# Long enough that the conversation holds about the context reported; a shorter one has Claude Code compact to the
# turn's prompt alone, which keeps no point before the turn.
LONG_ONE: Final = "one " + "lorem ipsum " * 25000
LONG_TWO: Final = "two " + "dolor sit " * 25000

#: The prompts the cases send, each beside the reply the model gives it.
SAID: Final = tuple(text for word in ("one", "two", "three", "four") for text in (word, f"reply to {word}"))

#: The refusal of the point before a turn the conversation holds no message of.
NO_POINT: Final = (
    "turn {} has no point in the engine's conversation: the conversation was cleared since, or Claude Code showed the "
    "kind no message of it; name another turn"
)

#: The refusal of the point before a turn behind a compaction.
COMPACTED: Final = (
    "turn {} has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only its "
    "summary and the last messages before it; name another turn"
)

#: The refusal of the point before a turn a rewind's cut dropped.
CUT: Final = "turn {} has no point in the conversation Claude Code resumes: a rewind dropped it; name another turn"


async def conversing(stack: TaiStack, uniq: Callable[[str], str], **fields: Any) -> tuple[ApiClient, str]:
    """A person and their opened session of a fresh template of the kind, ``fields`` the template's."""
    api = await signed_in(stack, uniq)
    return api, await claude_session(api, uniq, **fields)


def reply(text: str) -> dict[str, Any]:
    """The model's reply that ends the turn of ``text``."""
    return {"content": f"reply to {text}"}


def run_in_background(command: str) -> dict[str, Any]:
    """The model's reply that has Claude Code run ``command`` as a background task."""
    return tool_call("Bash", command=command, description="wait", run_in_background=True)


def waits_for(path: Path) -> str:
    """A shell command that ends once ``path`` is there."""
    return f"until [ -e {path} ]; do sleep 0.1; done"


async def backgrounded(
    stack: TaiStack, api: ApiClient, llm_stub: LlmStub, session_id: str, *then: dict[str, Any]
) -> Path:
    """Run a turn of ``one`` that starts a background task, ``then`` the model's replies after that turn's; the file
    whose making ends the task. The session's template runs the shell unasked."""
    go = session_workspace(stack, session_id) / "go"
    llm_stub.script([run_in_background(waits_for(go)), reply("one"), *then])
    await turn_ended(api, session_id, await sent_turn(api, session_id, "one"))
    return go


async def notified(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, session_id: str) -> int:
    """Run a turn of ``one`` that starts a background task, then the turn Claude Code begins of its own at the task's
    end, which answers ``noted``; the number that turn opened as. The session's template runs the shell unasked and
    keeps its engine running."""
    go = await backgrounded(stack, api, llm_stub, session_id, {"content": "noted"})
    go.touch()
    opened = await event(api, session_id, "turn.ended", count=2)
    return int(opened["turn"])


async def folded(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, session_id: str) -> int:
    """Run a turn of ``one`` that starts a background task; at the task's end Claude Code begins a turn of its own,
    whose first model call is held while the turn of ``two`` is sent, and whose tool call ends once Claude Code queued
    ``two``, which it then folds into that turn, answered ``reply to two``. The number of the turn of ``two``, ended.
    The session's template runs the shell unasked and keeps its engine running."""
    queued = waits_until_queued(claude_code_projects(engine_home(stack, session_id)), "two")
    go = await backgrounded(stack, api, llm_stub, session_id)
    llm_stub.script([tool_call("Bash", command=queued, description="wait"), reply("two")])
    llm_stub.hold()
    go.touch()
    await model_held(llm_stub)
    number = await sent_turn(api, session_id, "two")
    llm_stub.release()
    await turn_ended(api, session_id, number)
    return number


async def said(api: ApiClient, llm_stub: LlmStub, session_id: str, *texts: str) -> None:
    """Run a turn of each text, in order, each answered ``reply to <its text>``."""
    for text in texts:
        llm_stub.script([reply(text)])
        assert await input_reply(api, session_id, text) == f"reply to {text}"


#: A reply that passes the sandbox's output bound many times over.
_LONG_REPLY: Final = "x" * (10 * 1024 * 1024)


async def long_reply(api: ApiClient, llm_stub: LlmStub, stack: TaiStack, session_id: str, text: str) -> None:
    """Run a turn of ``text``, answered with ten mebibytes, which the conversation keeps."""
    llm_stub.script([{"content": _LONG_REPLY}])
    await ran_to_end(api, session_id, text)
    assert conversation(engine_home(stack, session_id))[-2:] == [text, _LONG_REPLY]


async def wrote(api: ApiClient, llm_stub: LlmStub, stack: TaiStack, session_id: str, *texts: str) -> None:
    """Run a turn of each text, in order, in which Claude Code writes the text into ``NOTES`` and answers
    ``reply to <its text>``."""
    notes = session_workspace(stack, session_id) / NOTES
    for text in texts:
        llm_stub.script([tool_call("Write", file_path=str(notes), content=text), reply(text)])
        assert await input_reply(api, session_id, text) == f"reply to {text}"
        assert notes.read_text(encoding="utf-8") == text


async def cleared(api: ApiClient, session_id: str) -> None:
    """Run a turn of ``/clear``, which Claude Code answers itself."""
    await ran_to_end(api, session_id, "/clear")


async def compacted(api: ApiClient, llm_stub: LlmStub, session_id: str) -> None:
    """Run a turn of ``/compact``, its summary the model's."""
    llm_stub.script([{"content": SUMMARY}])
    await ran_to_end(api, session_id, "/compact")


async def auto_compacted(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, session_id: str) -> None:
    """Run the turns of ``LONG_ONE``, ``LONG_TWO``, whose reply reports ``REPORTED_CONTEXT``, and ``three``, in which
    Claude Code compacts by itself before it asks the model. The session's template is ``AUTO_COMPACTING``."""
    llm_stub.script([reply("one"), {**reply("two"), "usage": REPORTED_CONTEXT}, {"content": SUMMARY}, reply("three")])
    for text in (LONG_ONE, LONG_TWO, "three"):
        await ran_to_end(api, session_id, text)
    assert [boundary["compactMetadata"]["trigger"] for boundary in _boundaries(stack, session_id)] == ["auto"]


async def compacted_after_a_silent_hook(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, session_id: str) -> None:
    """Run the turns of ``zero``, ``LONG_ONE`` and ``LONG_TWO``, whose tool call reports ``REPORTED_CONTEXT``, so that
    Claude Code compacts by itself inside that turn, after the ``PostToolUse`` hook that printed nothing: the
    compaction's boundary names as its logical parent a message Claude Code never stored. The session's template is
    ``SILENT_HOOK_AUTO_COMPACTING``."""
    silent = {**tool_call("Bash", command="true", description="nothing"), "usage": REPORTED_CONTEXT}
    llm_stub.script([reply("zero"), reply("one"), silent, {"content": SUMMARY}, reply("two")])
    for text in ("zero", LONG_ONE, LONG_TWO):
        await ran_to_end(api, session_id, text)
    (boundary,) = _boundaries(stack, session_id)
    stored = {entry["uuid"] for entry in kept_entries(engine_home(stack, session_id)) if "uuid" in entry}
    parent = boundary["logicalParentUuid"]
    assert (boundary["compactMetadata"]["trigger"], isinstance(parent, str), parent in stored) == ("auto", True, False)


def _boundaries(stack: TaiStack, session_id: str) -> list[dict[str, Any]]:
    return [entry for entry in kept_entries(engine_home(stack, session_id)) if "compactMetadata" in entry]


async def ran_to_end(api: ApiClient, session_id: str, text: str) -> None:
    """Run a turn of ``text`` to its end, whatever it answers, and the session idle after it."""
    await turn_ended(api, session_id, await sent_turn(api, session_id, text))
    await state(api, session_id, "idle")


async def sent_nothing(stack: TaiStack, api: ApiClient, session_id: str) -> None:
    """Run a turn whose Claude Code is killed as it starts, before it reads the turn's message."""
    number = await sent_turn(api, session_id, "one")
    signal_claude_code(stack, session_id, signal.SIGKILL)
    await turn_ended(api, session_id, number)


def engine_down(home: Path) -> None:
    """Return once no engine runs on ``home``."""
    wait_for(lambda: not engine_lives(home), deadline=SESSION_DEADLINE, message=f"an engine still runs on {home}")


def half_cut(home: Path, turn: int) -> None:
    """Leave ``home``, whose engine is down and whose template keeps no checkpoints, as a rewind to before ``turn``
    that died between the cut's two writes leaves it: the act's record with its files' part over, the conversation
    cut by the engine's own writer, and the turns ledger as it stood, ``turn``'s line among it. Nothing runs between
    those two writes, so no signal lands there: the files on the home are what reach that state."""
    assert not engine_lives(home)
    conversation_id = kept_conversation(home)
    assert conversation_id is not None
    path = transcript(home, conversation_id)
    written = engine_transcript.Transcript(tuple(transcript_entries(path)))
    message = turns_ledger.TurnsLedger(home).read().first_message(turn)
    assert message is not None
    entry = written.turn_entry(message)
    assert entry is not None
    record = rewind_record.RewindRecord(home)
    record.end_files(record.begin(turn, files_restored=False))
    conversation_end.append_cut_record(
        path, conversation_id=conversation_id, point=written.point_before(entry), cut_entry=entry["uuid"]
    )


async def engine_died(api: ApiClient, session_id: str) -> None:
    """Return once the session's engine was found gone and the session is idle again."""
    await coded_error(api, session_id, "engine_gone")
    await state(api, session_id, "idle")


async def coded_error(
    api: ApiClient, session_id: str, code: str, *, count: int = 1, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The ``count``-th ``error`` of the session's log with ``code``, waited for up to ``deadline`` seconds."""

    async def logged() -> dict[str, Any] | None:
        coded = [frame for frame in await events_named(api, session_id, "error") if frame["data"]["code"] == code]
        return coded[count - 1] if len(coded) >= count else None

    return await wait_for_async(
        logged, deadline=deadline, message=f"session {session_id} never logged {count} error {code}"
    )


async def forked(api: ApiClient, source: str, *, turn: int | None = None) -> str:
    """A session forked from ``source`` before ``turn``, or from its whole conversation, once it is open; its id."""
    fork = str((await api.post(f"/api/sessions/{source}/fork", json={} if turn is None else {"turn": turn}))["id"])
    await event(api, fork, "session.opened")
    return fork


async def rewound(api: ApiClient, session_id: str, turn: int, *, count: int = 1) -> bool:
    """Rewind the session to before ``turn``, its ``count``-th rewind; whether its files were restored."""
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": turn})
    marked = await event(api, session_id, "session.rewound", count=count)
    assert marked["data"]["turn"] == turn
    return bool(marked["data"]["files_restored"])


async def rewind_refused(
    api: ApiClient, session_id: str, turn: int, *, count: int = 1, deadline: float = SESSION_DEADLINE
) -> str:
    """Rewind the session to before ``turn``, its ``count``-th refused rewind, waited for up to ``deadline``
    seconds; the refusal's text."""
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": turn})
    refused = await coded_error(api, session_id, "rewind_refused", count=count, deadline=deadline)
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


def asked(llm_stub: LlmStub, text: str, among: Collection[str]) -> list[str]:
    """What the model was asked of ``among`` in the first call of the turn of ``text``: each text of ``among`` the
    call's messages hold, in order, apart from all Claude Code adds of its own."""
    return [said for said in call_texts(llm_stub, text) if said in among]


def call_texts(llm_stub: LlmStub, text: str) -> list[str]:
    """Every text the messages of the first call of the turn of ``text`` hold, in order."""
    return _texts_of(first_call(llm_stub, text)["messages"])


def first_call(llm_stub: LlmStub, text: str) -> dict[str, Any]:
    """The model's first call of the turn of ``text``."""
    for request in llm_stub.message_turns:
        if text in _texts_of(_since_the_last_reply(request["messages"])):
            return request
    calls = [_texts_of(request["messages"]) for request in llm_stub.message_turns]
    raise AssertionError(f"the model was never asked {text!r}; what each call held: {calls}")


def _since_the_last_reply(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    replies = [index for index, message in enumerate(messages) if message["role"] == "assistant"]
    return messages[replies[-1] + 1 :] if replies else messages


def _texts_of(messages: list[dict[str, Any]]) -> list[str]:
    return [text for message in messages for text in content_texts(message["content"])]


def kept_conversation(home: Path) -> str | None:
    """The id of the conversation the engine of ``home`` goes on with; ``None`` where it has none."""
    stored = home / conversation_files.CONVERSATION_ID_FILE
    return stored.read_text(encoding="utf-8").strip() if stored.exists() else None


def claude_code_projects(home: Path) -> Path:
    """The folder of Claude Code's projects on the home of the engine's ``home``, each project's transcripts in it."""
    return conversation_files.projects_directory(home.parent / conversation_files.CLAUDE_CODE_DIRECTORY)


def transcripts(home: Path) -> list[Path]:
    """Every transcript Claude Code keeps on the home of the engine's ``home``."""
    return sorted(claude_code_projects(home).glob("*/*.jsonl"))


def transcript(home: Path, conversation_id: str) -> Path:
    """The one transcript of the conversation ``conversation_id`` on the home of the engine's ``home``."""
    name = conversation_files.transcript_name(conversation_id)
    (found,) = [path for path in transcripts(home) if path.name == name]
    return found


def kept_entries(home: Path) -> list[dict[str, Any]]:
    """The entries of the conversation the engine of ``home`` goes on with, in order."""
    conversation_id = kept_conversation(home)
    assert conversation_id is not None
    return transcript_entries(transcript(home, conversation_id))


def spoken(found: list[dict[str, Any]]) -> list[str]:
    """The text of each message of ``found`` a person or the model wrote, in order: no entry Claude Code keeps for
    itself, no tool's call or result."""
    return [
        text
        for entry in found
        if entry.get("type") in {"user", "assistant"} and not entry.get("isMeta")
        for text in content_texts(entry["message"]["content"])
    ]


def hook_entry(entry: dict[str, Any]) -> bool:
    """Whether ``entry`` is what Claude Code kept of a ``SessionStart`` hook that ran and said something."""
    attachment = entry.get("attachment") or {}
    return entry.get("type") == "attachment" and str(attachment.get("hookName", "")).startswith("SessionStart:")


def conversation(home: Path) -> list[str]:
    """What each message of the conversation the engine of ``home`` goes on with says, in order."""
    return spoken(kept_entries(home))


def copied_entries(stack: TaiStack, fork: str) -> list[dict[str, Any]]:
    """The entries the fork ``fork`` was given of its source's conversation; none where nothing was."""
    home = engine_home(stack, fork)
    if kept_conversation(home) is None:
        assert transcripts(home) == []
        return []
    return [entry for entry in kept_entries(home) if "forkedFrom" in entry]


def copied(stack: TaiStack, fork: str) -> list[str]:
    """What each message the fork ``fork`` was given of its source's conversation says; none where nothing was."""
    return spoken(copied_entries(stack, fork))


def ledger(home: Path) -> list[str]:
    """The lines of the engine's ledger of turns on ``home``; none where it has none."""
    return [str(line) for line in turns_ledger.TurnsLedger(home).read().lines]


def lines_below(home: Path, turn: int) -> list[str]:
    """The lines of the engine's ledger of turns on ``home`` of the turns below ``turn``: what a rewind to before
    ``turn`` leaves of it."""
    return [str(line) for line in turns_ledger.TurnsLedger(home).read().turns_before(turn)]


def recorded_rewind(home: Path) -> rewind_record.RecordedRewind | None:
    """The engine's record of the last rewind on ``home``; ``None`` where it has none."""
    return rewind_record.RewindRecord(home).read()
