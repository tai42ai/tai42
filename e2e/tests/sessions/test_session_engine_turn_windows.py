"""An engine turn asked for in the window between its command's write and the holder's execution of it, while
something else ends what the turn would run on: the command is not applied, ``error {engine_turn_refused}`` at turn
``0`` with why, the engine's ``open_turn`` call raising it, and no ``turn.started``.

The fake kind raises its event inside the holder's ``kind.rewind`` or ``kind.shutdown`` and holds that call until the
test releases it through a host directory (``tai42_e2e_kinds.host_signals``), which passes outside the compute: in the
window the engine fails the session itself, the holder's version move shuts the engine down, or the ledger's recovery
puts the compute to sleep (the sandbox probe ending it behind the platform's back). The event can be held before its
``open_turn`` too, so a files act's ``wake`` is written ahead of the engine turn's command, read from the stack's
store before the event is let go. An event the engine presents twice while the holder runs a fork opens one turn at
the fork's end, its second call answered after that turn ended.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import (
    close,
    event,
    events,
    final_text,
    opened,
    person,
    sandbox_probe,
    state,
    template,
    written_commands,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for, wait_for_async
from tai42_e2e_kinds.engine_state import ENGINE_ACTS_FILE
from tai42_e2e_kinds.host_signals import ASKED_FILE, HOLDING_FILE, OPEN_FILE, RELEASE_FILE, read_opened
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The refusal of an engine turn whose engine ended before the holder executed its command.
ENGINE_ENDED = "engine ended before the turn opened"


def _script(signal_dir: Path, at: str, **extra: Any) -> dict[str, Any]:
    return {"engine_event": "noticed", "engine_event_at": at, "signal_dir": str(signal_dir), **extra}


def _in_the_window(signal_dir: Path) -> None:
    """Wait until the engine's ``open_turn`` asked for its turn and the holder is held."""
    asked = signal_dir / ASKED_FILE
    wait_for(lambda: asked.is_file() or None, deadline=30.0, message="the engine never asked for its turn")


def _release(signal_dir: Path) -> None:
    (signal_dir / RELEASE_FILE).write_text("release", encoding="utf-8")


async def _refused(api: ApiClient, session_id: str, message: str, signal_dir: Path) -> None:
    """The engine turn's command refused at turn ``0`` with ``message``, its call raising it, no ``turn.started``."""
    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]) == (0, {"code": "engine_turn_refused", "message": message})
    (opened_turn,) = wait_for(lambda: read_opened(str(signal_dir)), deadline=30.0, message="open_turn never answered")
    assert opened_turn.raised is not None
    assert message in opened_turn.raised
    engine_turns = [
        frame
        for frame in await events(api, session_id)
        if frame["event"] == "turn.started" and frame["data"].get("origin", {}).get("source") == "engine"
    ]
    assert engine_turns == []


async def _runs_the_next_input(api: ApiClient, session_id: str, reply: str) -> None:
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "next"})
    started = await event(api, session_id, "turn.started", count=2)
    await event(api, session_id, "turn.ended", count=2)
    assert await final_text(api, session_id, started["turn"]) == reply


async def _rewound_into_the_window(api: ApiClient, session_id: str, signal_dir: Path) -> None:
    """Run one turn, then rewind to it: the holder held in ``kind.rewind`` with the engine's command written."""
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.ended")
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
    _in_the_window(signal_dir)


async def test_an_engine_turn_whose_engine_failed_the_session_in_its_window_is_refused_with_the_failure(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    script = _script(tmp_path, "rewind", engine_turn_then="fail", fail_code="engine_crashed", fail_text="it crashed")
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await _rewound_into_the_window(api, session_id, tmp_path)
    _release(tmp_path)

    await _refused(api, session_id, "session failed (engine_crashed)", tmp_path)
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "engine_crashed", "message": "it crashed"}
    assert (await state(api, session_id, "failed"))["compute"] == "none"
    await _runs_the_next_input(api, session_id, "echo: next")
    await close(api, session_id)


async def test_an_engine_turn_asked_for_while_a_version_move_shuts_its_engine_down_is_refused_on_the_new_engine(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, keep_running=True, kind_settings=_script(tmp_path, "shutdown"))
    session_id = await opened(api, agent)
    await api.post(
        f"/api/agents/{agent}/versions",
        json={"kind": FAKE_KIND, "instructions": "v2", "keep_running": True, "kind_settings": {"reply_prefix": "v2: "}},
    )
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    _in_the_window(tmp_path)
    _release(tmp_path)

    await event(api, session_id, "session.agent_version")
    await _refused(api, session_id, ENGINE_ENDED, tmp_path)
    detail = await state(api, session_id, "idle")
    assert (detail["agent_version"], detail["compute"]) == (2, "running")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "next"})
    started = await event(api, session_id, "turn.started")
    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, started["turn"]) == "v2: next"
    await close(api, session_id)


@pytest.mark.needs("probe-tools")
async def test_an_engine_turn_whose_compute_the_recovery_slept_in_its_window_is_refused_with_no_shutdown(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    script = _script(tmp_path, "rewind", record_engine_acts=True)
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await _rewound_into_the_window(api, session_id, tmp_path)
    lost = (await api.get(f"/api/sessions/{session_id}"))["sandbox_session_id"]
    await sandbox_probe(sessions_stack, "end_compute", session_id=lost)
    await sandbox_probe(sessions_stack, "recover")
    _release(tmp_path)

    await _refused(api, session_id, ENGINE_ENDED, tmp_path)
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["compute"], detail["compute_cause"]) == ("asleep", "recovered"), detail
    await _runs_the_next_input(api, session_id, "echo: next")
    acts = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ENGINE_ACTS_FILE}")
    # The engine the recovery ended is never shut down; the woken engine's acts follow.
    assert "shutdown" not in acts.content.decode().split()
    await close(api, session_id)


async def _engine_acts(api: ApiClient, session_id: str) -> list[str]:
    acts = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ENGINE_ACTS_FILE}")
    assert acts.status_code == 200, acts.text
    return acts.content.decode().split()


@pytest.mark.needs("probe-tools", "store:postgres")
async def test_an_engine_turn_written_behind_a_files_act_s_wake_in_the_recovery_window_is_refused_on_the_woken_engine(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    script = _script(tmp_path, "rewind", record_engine_acts=True, hold_before_open=True)
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.ended")
    starts = (await _engine_acts(api, session_id)).count("start")
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
    holding = tmp_path / HOLDING_FILE
    wait_for(lambda: holding.is_file() or None, deadline=30.0, message="the engine never held its event")
    lost = (await api.get(f"/api/sessions/{session_id}"))["sandbox_session_id"]
    await sandbox_probe(sessions_stack, "end_compute", session_id=lost)
    await sandbox_probe(sessions_stack, "recover")

    put = asyncio.ensure_future(
        api.request_raw("PUT", f"/api/sessions/{session_id}/files/after.txt", content=b"after the wake")
    )

    async def wake_written() -> bool:
        return "wake" in written_commands(sessions_stack, session_id)

    await wait_for_async(wake_written, deadline=30.0, message="the files act never wrote its wake")
    (tmp_path / OPEN_FILE).write_text("open", encoding="utf-8")

    async def asked() -> bool:
        return (tmp_path / ASKED_FILE).is_file()

    await wait_for_async(asked, deadline=30.0, message="the engine never asked for its turn")
    _release(tmp_path)

    served = await put
    assert served.status_code == 200, served.text
    await _refused(api, session_id, ENGINE_ENDED, tmp_path)
    commands = written_commands(sessions_stack, session_id)
    assert commands.index("wake") < commands.index("engine_turn"), commands
    names = [frame["event"] for frame in await events(api, session_id)]
    assert names.count("session.woke") == 1
    detail = await state(api, session_id, "idle")
    assert detail["compute"] == "running", detail
    await _runs_the_next_input(api, session_id, "echo: next")
    assert (await _engine_acts(api, session_id)).count("start") == starts + 1
    await close(api, session_id)


async def test_an_event_presented_twice_behind_a_fork_opens_one_turn_and_its_second_call_raises_after_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    script = _script(tmp_path, "fork", present_twice=True)
    source = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    # The engine's two calls wait behind the fork, held in kind.fork until the test releases it.
    _in_the_window(tmp_path)
    _release(tmp_path)

    await event(api, forked, "session.opened")
    await event(api, source, "session.forked")
    answered = wait_for(
        lambda: calls if len(calls := read_opened(str(tmp_path))) == 2 else None,
        deadline=30.0,
        message="the engine's two open_turn calls never both answered",
    )
    engine_turns = [
        frame
        for frame in await events(api, source)
        if frame["event"] == "turn.started" and frame["data"].get("origin", {}).get("source") == "engine"
    ]
    (opened_turn,) = engine_turns
    number = opened_turn["turn"]
    assert [call.raised for call in answered] == [None, f"turn {number} ended"]
    logged = await events(api, source)
    ended = [frame for frame in logged if frame["event"] == "turn.ended"]
    assert [frame["turn"] for frame in ended] == [number]
    # The second call's refusal is the call's: nothing of it is written to the log.
    assert [frame for frame in logged if frame["event"] == "error"] == []
    await close(api, forked)
    await close(api, source)
