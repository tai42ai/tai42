"""The engine of a ``claude_code`` session ending inside a rewind: read from what it left on the home, the rewind
refused with the text of where it stopped and finished by a rewind again to the same turn; and the engine's daemon
killed after a rewind with the next prompt written, its guard ending Claude Code."""

from __future__ import annotations

import os
import signal
from collections.abc import Awaitable, Callable
from typing import Any, Final

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_log import event_names, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for

from ._claude_conversation import (
    CHECKPOINTS,
    NOTES,
    SAID,
    WRITES,
    asked,
    coded_error,
    conversing,
    engine_died,
    reply,
    rewound,
    said,
    wrote,
)
from ._claude_home import conversation, recorded_rewind
from ._claude_support import (
    ENGINE_ENDED,
    SCRIPTED_LEG,
    claude_code_pids,
    engine_home,
    model_held,
    session_workspace,
    signal_claude_code,
    signal_engine_daemon,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

#: The ``fatal`` of an engine whose Claude Code, connected for the restore of the files, never answered.
RESTORE_LOST: Final = "Exception: Control request timeout: initialize"

#: The refusal of a rewind to before turn 2 its engine's end left part done.
PENDING: Final = (
    "the engine ended during the rewind to turn 2; the files may be restored to its point already and the "
    "conversation may be cut already: rewind again to finish it"
)

#: How long the SDK waits for a Claude Code it connects, and a little more.
_SDK_GIVES_UP_SECONDS: Final = 90.0

#: The act that asks the session's rewind to before turn 2 and ends its engine inside it.
type RewindEnd = Callable[[TaiStack, ApiClient, str], Awaitable[None]]


async def _ask_rewind(api: ApiClient, session_id: str) -> None:
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 2})


async def _engine_killed_as_asked(stack: TaiStack, api: ApiClient, session_id: str) -> None:
    """The engine stopped, the rewind asked, then the engine killed: nothing of the rewind is done."""
    signal_engine_daemon(stack, session_id, signal.SIGSTOP)
    await _ask_rewind(api, session_id)
    signal_engine_daemon(stack, session_id, signal.SIGKILL)


async def _engine_killed_restoring(stack: TaiStack, api: ApiClient, session_id: str) -> None:
    """The engine killed while the Claude Code it connects for the restore of the files is held stopped."""
    await _ask_rewind(api, session_id)
    stopped = signal_claude_code(stack, session_id, signal.SIGSTOP)
    signal_engine_daemon(stack, session_id, signal.SIGKILL)
    os.kill(stopped, signal.SIGKILL)


async def _restore_lost(stack: TaiStack, api: ApiClient, session_id: str) -> None:
    """The Claude Code the engine connects for the restore of the files held stopped until the SDK gives up on it."""
    await _ask_rewind(api, session_id)
    stopped = signal_claude_code(stack, session_id, signal.SIGSTOP)
    wait_for(
        lambda: stopped not in claude_code_pids(stack, session_id),
        deadline=_SDK_GIVES_UP_SECONDS,
        message=f"the engine of {session_id} never gave up on its silent Claude Code",
    )


async def _errors(api: ApiClient, session_id: str) -> list[tuple[int, dict[str, Any]]]:
    return [(frame["turn"], frame["data"]) for frame in await events_named(api, session_id, "error")]


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("end", "keep_running", "gone", "refusal"),
    [
        pytest.param(_engine_killed_as_asked, True, ENGINE_ENDED, ENGINE_ENDED, id="killed_as_asked"),
        pytest.param(_engine_killed_restoring, False, ENGINE_ENDED, PENDING, id="killed_restoring"),
        pytest.param(_restore_lost, False, RESTORE_LOST, PENDING, id="restore_lost"),
    ],
)
async def test_a_rewind_its_engine_ended_in_is_refused_with_where_it_stopped_cuts_nothing_and_a_rewind_again_ends_it(
    claude_agent_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    end: RewindEnd,
    keep_running: bool,
    gone: str,
    refusal: str,
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings={**WRITES, **CHECKPOINTS}, keep_running=keep_running)
    await wrote(api, llm_stub, stack, session_id, "one", "two")
    await end(stack, api, session_id)
    refused = await coded_error(api, session_id, "rewind_refused", deadline=_SDK_GIVES_UP_SECONDS)
    assert refused["data"]["message"] == refusal
    assert await _errors(api, session_id) == [
        (0, {"code": "engine_gone", "message": gone}),
        (0, {"code": "rewind_refused", "message": refusal}),
    ]
    assert "session.rewound" not in await event_names(api, session_id)
    await state(api, session_id, "idle")
    await said(api, llm_stub, session_id, "three")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "two", "reply to two", "three"]

    assert await rewound(api, session_id, 2) is True
    assert (session_workspace(stack, session_id) / NOTES).read_text(encoding="utf-8") == "one"
    record = recorded_rewind(engine_home(stack, session_id))
    assert record is not None
    assert (record.turn, record.files_done) == (2, True)
    await said(api, llm_stub, session_id, "four")
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "four"]
    await close(api, session_id)


async def test_a_prompt_written_after_a_rewind_before_the_daemon_was_killed_is_the_conversation_s_after(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq)
    await said(api, llm_stub, session_id, "one", "two")
    assert await rewound(api, session_id, 2) is False
    llm_stub.script([reply("three")])
    llm_stub.hold()
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "three"})
    # The prompt is in the conversation once the model is asked it.
    await model_held(llm_stub)
    signal_engine_daemon(stack, session_id, signal.SIGKILL)
    await engine_died(api, session_id)
    llm_stub.reset()
    assert conversation(engine_home(stack, session_id))[-1] == "three"

    await said(api, llm_stub, session_id, "four")
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "four"]
    await close(api, session_id)
