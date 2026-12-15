"""Shared helpers of the ``claude_code`` sets: a person signed in, a session of the kind, the script its engine plays,
and what the engine left on the session's home.

A set drives the ``claude_agent_stack`` fixture through the sessions' doors (``tai42_e2e.session_driving``). The
fake sandbox runs the scripted engine in the place of the engine's daemon, so what the engine does in a case is the
script the case puts with :func:`play`. The kind's settings are the deployment's: a case changes one with
``tai42_e2e.restarts.deployment_settings``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tai42_contract.agent_kinds import KIND_EVENT_NAMES

from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import SESSION_DEADLINE, events, events_named, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, home_disk
from tai42_e2e_fixtures.scripted_engine.case_slot import case_slot, put_case
from tai42_e2e_fixtures.scripted_engine.wire import protocol

#: The kind's name, and its sign-in connector's id.
CLAUDE_CODE = "claude_code"

#: The scripts the sets' engines play.
ENGINE_SCRIPTS = Path(__file__).with_name("engine_scripts")

#: The script that plays in each turn the steps its input names; its docstring says which.
PLAYS_EACH_INPUT = ENGINE_SCRIPTS / "plays_each_input.py"

#: The home of a session as its engine sees it.
SANDBOX_HOME = "/home/sandbox"

#: The deadline of every command the kind runs in a session, where a case waits it out.
EXEC_DEADLINE_SECONDS = 5

#: The setting that bounds every command the kind runs in a session.
EXEC_DEADLINE_SETTING = "TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS"


def play(stack: TaiStack, case_script: Path) -> None:
    """Have every engine ``stack`` starts from now on play ``case_script``."""
    put_case(case_slot(Path(stack.resources.storage_root)), case_script)


async def signed_in(stack: TaiStack, uniq: Callable[[str], str]) -> ApiClient:
    """A person holding their own connection of the kind's connector, by its ``api_key`` way."""
    api = person(stack, uniq)
    await start_connect(api, CLAUDE_CODE, way="api_key", fields={"anthropic_api_key": uniq("key")})
    return api


async def stored_folder(api: ApiClient, uniq: Callable[[str], str], files: dict[str, str]) -> str:
    """A stored folder holding ``files``, the text of each by its path; its source."""
    source = uniq("folder").replace("_", "-")
    for path, text in files.items():
        await api.post("/api/storage/resources", json={"id": f"{source}/{path}", "content_text": text})
    return source


async def wake(api: ApiClient, session_id: str) -> None:
    """Write a file through the files door, which wakes a session whose compute is down.

    Its answer is not read: an engine's start that fails after the wake ends the compute under the write.
    """
    await api.request_raw("PUT", f"/api/sessions/{session_id}/files/notes.txt", content=b"awake")


async def claude_session(api: ApiClient, uniq: Callable[[str], str], **fields: Any) -> str:
    """An opened session of a fresh template of the kind, ``fields`` the template's; its id."""
    return await opened(api, await template(api, uniq, kind=CLAUDE_CODE, **fields))


async def playing(stack: TaiStack, uniq: Callable[[str], str], **fields: Any) -> tuple[ApiClient, str]:
    """A person signed in, and an opened session of theirs whose engine plays each input; ``fields`` its template's."""
    api = await signed_in(stack, uniq)
    play(stack, PLAYS_EACH_INPUT)
    return api, await claude_session(api, uniq, **fields)


def steps(turn: Sequence[dict[str, Any]] = (), after: Sequence[dict[str, Any]] = ()) -> str:
    """The input text that has ``plays_each_input.py`` play ``turn`` in the input's turn and ``after`` past its end."""
    return json.dumps({"turn": list(turn), "after": list(after)})


async def sent_turn(api: ApiClient, session_id: str, text: str, **body: Any) -> int:
    """Send the input ``text`` to a session no turn runs on; the number of the turn it started."""
    sent = await api.post(f"/api/sessions/{session_id}/input", json={"text": text, **body})
    assert sent["turn"] is not None, sent
    return int(sent["turn"])


async def turn_ended(
    api: ApiClient, session_id: str, turn: int, *, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The ``turn.ended`` of turn ``turn``, once the log holds it."""

    async def logged() -> dict[str, Any] | None:
        ended = [frame for frame in await events_named(api, session_id, "turn.ended") if frame["turn"] == turn]
        return ended[0] if ended else None

    return await wait_for_async(logged, deadline=deadline, message=f"session {session_id} never ended turn {turn}")


async def played(
    api: ApiClient, session_id: str, turn: Sequence[dict[str, Any]] = (), after: Sequence[dict[str, Any]] = ()
) -> int:
    """Run an input's turn whose engine plays ``turn``, then ``after``, to its ``turn.ended``; the turn's number."""
    number = await sent_turn(api, session_id, steps(turn, after))
    await turn_ended(api, session_id, number)
    return number


async def kind_events(api: ApiClient, session_id: str, turn: int) -> list[tuple[str, dict[str, Any]]]:
    """The name and the data of each event of the kind's vocabulary the log holds under ``turn``, in order."""
    return [
        (frame["event"], frame["data"])
        for frame in await events(api, session_id)
        if frame["turn"] == turn and frame["event"] in KIND_EVENT_NAMES
    ]


def engine_home(stack: TaiStack, session_id: str) -> Path:
    """Where the engine of ``session_id`` keeps its state, on the host: the fake provider's home disk of the session."""
    return Path(home_disk(stack.config.env[ROOT_SETTING], session_id), ".tai42")


async def written_down(home: Path, record: str, count: int) -> list[dict[str, Any]]:
    """The lines of ``record`` a script wrote on the engine's ``home``, in order, once ``count`` are written."""

    async def written() -> list[str] | None:
        path = home / record
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        lines = text.splitlines() if text.endswith("\n") else []
        return lines if len(lines) >= count else None

    lines = await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"{home} never had {count} {record}")
    assert len(lines) == count, lines
    return [json.loads(line) for line in lines]


async def starts(home: Path, count: int) -> list[dict[str, Any]]:
    """The ``engine_id``, ``options`` and ``remote_control`` of each start of ``stays_up.py`` on the engine's
    ``home``, in order, once ``count`` are written; each has placed its credential file by then."""
    return await written_down(home, "starts", count)


def assert_engine_code_written(home: Path) -> None:
    """Assert the engine's ``home`` holds the engine's modules as the installed package ships them."""
    shipped = Path(protocol.__file__).parent
    assert {module.name: module.read_bytes() for module in (home / "engine").glob("*.py")} == {
        module.name: module.read_bytes() for module in shipped.glob("*.py")
    }
