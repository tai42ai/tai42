"""Shared helpers of the ``claude_code`` fork and rewind sets: a session of the kind and the turns its model is
scripted for, what the model was asked, what the conversation holds on a home, and the acts made or refused.

The engine and Claude Code run as they ship; the model's replies are the stack's ``llm_stub``'s.
"""

from __future__ import annotations

import signal
from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from tai42_e2e.claude_code_queue import queued_count
from tai42_e2e.claude_code_transcript import transcript_entries
from tai42_e2e.engine_code import rewind_record, turns_ledger
from tai42_e2e.engine_home_files import conversation_transcript, kept_conversation, transcripts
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
    turn_ended,
)

#: A template's settings that keep a checkpoint of each file Claude Code changes.
CHECKPOINTS: Final = {"file_checkpointing": {"enabled": True}}

#: A template's settings under which Claude Code writes the workspace's files without asking.
WRITES: Final = {"permission_mode": "acceptEdits"}


def _hook(event_name: str, command: str) -> dict[str, Any]:
    """The Claude Code settings under which it runs ``command`` at each ``event_name``."""
    return {"hooks": {event_name: [{"hooks": [{"type": "command", "command": command}]}]}}


def session_start_hook(command: str) -> dict[str, Any]:
    """A template's settings under which each Claude Code the engine connects runs ``command`` first."""
    return {"settings": _hook("SessionStart", command)}


#: The line a ``SESSION_START_HOOK`` says.
SESSION_START_SAID: Final = "a session began"

#: A template's settings whose ``SessionStart`` hook says a line as Claude Code begins a conversation.
SESSION_START_HOOK: Final = session_start_hook(f"echo {SESSION_START_SAID}")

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

#: The workspace file that holds the moment each silent hook ran, a line for each.
_HOOK_RUNS: Final = "hook-runs.txt"

#: ``AUTO_COMPACTING`` with the shell run unasked and a ``PostToolUse`` hook that prints nothing.
SILENT_HOOK_AUTO_COMPACTING: Final = {
    "settings": {
        **AUTO_COMPACTING["settings"],
        **BASH_ALLOWED["settings"],
        **_hook("PostToolUse", f"date -u +%FT%T.%3NZ >> {_HOOK_RUNS}"),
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
    whose first model call is held until Claude Code queued the turn of ``two``, sent meanwhile; that call's tool call
    ends the round ``two`` is folded at, and the turn answers ``reply to two``. The number of the turn of ``two``,
    ended. The session's template runs the shell unasked and keeps its engine running."""
    home = engine_home(stack, session_id)
    go = await backgrounded(stack, api, llm_stub, session_id)
    llm_stub.script([tool_call("Bash", command="true", description="nothing"), reply("two")])
    llm_stub.hold()
    go.touch()
    await model_held(llm_stub)
    before = queued_count(transcripts(home))
    number = await sent_turn(api, session_id, "two")
    wait_for(
        lambda: queued_count(transcripts(home)) > before,
        deadline=SESSION_DEADLINE,
        message=f"Claude Code of {session_id} never queued the turn of two",
    )
    llm_stub.release()
    await turn_ended(api, session_id, number)
    return number


async def said(api: ApiClient, llm_stub: LlmStub, session_id: str, *texts: str) -> None:
    """Run a turn of each text, in order, each answered ``reply to <its text>``."""
    for text in texts:
        llm_stub.script([reply(text)])
        answered = await input_reply(api, session_id, text)
        assert answered == f"reply to {text}", f"the turn of {text!r} of {session_id} was answered {answered!r}"


#: A reply that passes the sandbox's output bound many times over.
_LONG_REPLY: Final = "x" * (10 * 1024 * 1024)


async def long_reply(api: ApiClient, llm_stub: LlmStub, stack: TaiStack, session_id: str, text: str) -> None:
    """Run a turn of ``text``, answered with ten mebibytes, which the conversation keeps."""
    llm_stub.script([{"content": _LONG_REPLY}])
    await ran_to_end(api, session_id, text)
    last = conversation(engine_home(stack, session_id))[-2:]
    assert last == [text, _LONG_REPLY], (
        f"the conversation of {session_id} does not end with {text!r} and the long reply: its last messages begin "
        f"{[message[:80] for message in last]}"
    )


async def wrote(api: ApiClient, llm_stub: LlmStub, stack: TaiStack, session_id: str, *texts: str) -> None:
    """Run a turn of each text, in order, in which Claude Code writes the text into ``NOTES`` and answers
    ``reply to <its text>``."""
    notes = session_workspace(stack, session_id) / NOTES
    for text in texts:
        llm_stub.script([tool_call("Write", file_path=str(notes), content=text), reply(text)])
        answered = await input_reply(api, session_id, text)
        assert answered == f"reply to {text}", f"the turn of {text!r} of {session_id} was answered {answered!r}"
        written = notes.read_text(encoding="utf-8")
        assert written == text, f"the turn of {text!r} of {session_id} left {NOTES} holding {written!r}"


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
    _automatic_boundary(kept_entries(engine_home(stack, session_id)))


async def auto_compacted_after_a_silent_hook(
    stack: TaiStack, api: ApiClient, llm_stub: LlmStub, session_id: str
) -> None:
    """Run the turns of ``zero``, ``one`` and ``two``, whose tool call reports ``REPORTED_CONTEXT``, so that Claude Code
    compacts by itself inside that turn, after the ``PostToolUse`` hook that printed nothing. The turn of ``one`` lies
    before the messages the compaction keeps. The session's template is ``SILENT_HOOK_AUTO_COMPACTING``."""
    silent = {**tool_call("Bash", command="true", description="nothing"), "usage": REPORTED_CONTEXT}
    llm_stub.script([reply("zero"), reply("one"), silent, {"content": SUMMARY}, reply("two")])
    for text in ("zero", "one", "two"):
        await ran_to_end(api, session_id, text)
    entries = kept_entries(engine_home(stack, session_id))
    boundary = _automatic_boundary(entries)

    ran = (session_workspace(stack, session_id) / _HOOK_RUNS).read_text(encoding="utf-8").splitlines()
    assert len(ran) == 1, f"the hook of {session_id} ran at {ran}, not once"
    assert datetime.fromisoformat(ran[0]) < datetime.fromisoformat(boundary["timestamp"]), (
        f"the hook of {session_id} ran at {ran[0]}, the compaction at {boundary['timestamp']}"
    )
    said_by_hook = [entry for entry in entries if hook_entry(entry, "PostToolUse")]
    assert said_by_hook == [], f"the hook of {session_id} said something: {said_by_hook}"
    kept = {boundary["uuid"], *boundary["compactMetadata"].get("preservedMessages", {}).get("uuids", [])}
    first_kept = next(at for at, entry in enumerate(entries) if entry.get("uuid") in kept)
    assert "one" in spoken(entries[:first_kept]), (
        f"the compaction of {session_id} keeps the turn of one: {boundary['compactMetadata']}"
    )


def _automatic_boundary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """The boundary of the one compaction ``entries`` hold, which Claude Code began itself."""
    boundaries = [entry for entry in entries if "compactMetadata" in entry]
    triggers = [boundary["compactMetadata"]["trigger"] for boundary in boundaries]
    assert triggers == ["auto"], (
        f"the compactions' triggers were {triggers}, not one compaction Claude Code began itself"
    )
    return boundaries[0]


async def ran_to_end(api: ApiClient, session_id: str, text: str) -> None:
    """Run a turn of ``text`` to its end, whatever it answers, and the session idle after it."""
    await turn_ended(api, session_id, await sent_turn(api, session_id, text))
    await state(api, session_id, "idle")


async def sent_nothing(stack: TaiStack, api: ApiClient, session_id: str) -> None:
    """Run a turn whose Claude Code is killed as it starts, before it reads the turn's message."""
    number = await sent_turn(api, session_id, "one")
    signal_claude_code(stack, session_id, signal.SIGKILL)
    await turn_ended(api, session_id, number)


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
    assert marked["data"]["turn"] == turn, f"the rewind of {session_id} to before {turn} was marked {marked['data']}"
    return bool(marked["data"]["files_restored"])


async def rewind_refused(
    api: ApiClient, session_id: str, turn: int, *, count: int = 1, deadline: float = SESSION_DEADLINE
) -> str:
    """Rewind the session to before ``turn``, its ``count``-th refused rewind, waited for up to ``deadline``
    seconds; the refusal's text."""
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": turn})
    refused = await coded_error(api, session_id, "rewind_refused", count=count, deadline=deadline)
    assert refused["turn"] == 0, f"the refused rewind of {session_id} was logged under turn {refused['turn']}"
    return str(refused["data"]["message"])


async def fork_refused(api: ApiClient, source: str, turn: int) -> str:
    """Fork ``source`` before ``turn``, which the kind refuses: the new session failed and the source told, under one
    code; the refusal's text."""
    fork = str((await api.post(f"/api/sessions/{source}/fork", json={"turn": turn}))["id"])
    failed = await event(api, fork, "session.failed")
    refused = await coded_error(api, source, "fork_failed")
    assert failed["data"] == refused["data"], (
        f"the fork {fork} failed {failed['data']}, its source told {refused['data']}"
    )
    assert "session.forked" not in await event_names(api, source), f"{source} marked the refused fork {fork} made"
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


def kept_entries(home: Path) -> list[dict[str, Any]]:
    """The entries of the conversation the engine of ``home`` goes on with, in order."""
    conversation_id = kept_conversation(home)
    assert conversation_id is not None, f"the engine of {home} goes on with no conversation"
    return transcript_entries(conversation_transcript(home, conversation_id))


def spoken(found: list[dict[str, Any]]) -> list[str]:
    """The text of each message of ``found`` a person or the model wrote, in order: no entry Claude Code keeps for
    itself, no tool's call or result."""
    return [
        text
        for entry in found
        if entry.get("type") in {"user", "assistant"} and not entry.get("isMeta")
        for text in content_texts(entry["message"]["content"])
    ]


def hook_entry(entry: dict[str, Any], event_name: str) -> bool:
    """Whether ``entry`` is what Claude Code kept of an ``event_name`` hook that ran and said something."""
    attachment = entry.get("attachment") or {}
    return entry.get("type") == "attachment" and str(attachment.get("hookName", "")).startswith(f"{event_name}:")


def conversation(home: Path) -> list[str]:
    """What each message of the conversation the engine of ``home`` goes on with says, in order."""
    return spoken(kept_entries(home))


def copied_entries(stack: TaiStack, fork: str) -> list[dict[str, Any]]:
    """The entries the fork ``fork`` was given of its source's conversation, in the file's order; none where nothing
    was given."""
    home = engine_home(stack, fork)
    conversation_id = kept_conversation(home)
    if conversation_id is None:
        kept = transcripts(home)
        assert kept == [], f"the fork {fork} goes on with no conversation, yet Claude Code keeps {kept}"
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


def first_message(home: Path, turn: int) -> str | None:
    """The uuid of the first message of the turn ``turn`` in the engine's ledger of turns on ``home``; ``None`` where
    the turn has no line."""
    return turns_ledger.TurnsLedger(home).read().first_message(turn)


def recorded_rewind(home: Path) -> rewind_record.RecordedRewind | None:
    """The engine's record of the last rewind on ``home``; ``None`` where it has none."""
    return rewind_record.RewindRecord(home).read()
