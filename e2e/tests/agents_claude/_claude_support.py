"""Shared helpers of the ``claude_code`` sets: a person signed in, a session of the kind, the script its engine plays,
and what the engine left on the session's home.

A set drives the ``claude_agent_stack`` fixture through the sessions' doors (``tai42_e2e.session_driving``). The
fake sandbox runs the scripted engine in the place of the engine's daemon, so what the engine does in a case is the
script the case puts with :func:`play`. The kind's settings are the deployment's: a case changes one with
``tai42_e2e.restarts.deployment_settings``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import SESSION_DEADLINE, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, home_disk
from tai42_e2e_fixtures.scripted_engine.case_slot import case_slot, put_case
from tai42_e2e_fixtures.scripted_engine.wire import protocol

#: The kind's name, and its sign-in connector's id.
CLAUDE_CODE = "claude_code"

#: The scripts the sets' engines play.
ENGINE_SCRIPTS = Path(__file__).with_name("engine_scripts")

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


def engine_home(stack: TaiStack, session_id: str) -> Path:
    """Where the engine of ``session_id`` keeps its state, on the host: the fake provider's home disk of the session."""
    return Path(home_disk(stack.config.env[ROOT_SETTING], session_id), ".tai42")


async def starts(home: Path, count: int) -> list[dict[str, Any]]:
    """The ``engine_id`` and the ``options`` of each start of ``stays_up.py`` on the engine's ``home``, in order, once
    ``count`` are written; each has placed its credential file by then."""

    async def written() -> list[str] | None:
        record = home / "starts"
        lines = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
        return lines if len(lines) >= count else None

    lines = await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"{home} never had {count} starts")
    assert len(lines) == count, lines
    return [json.loads(line) for line in lines]


def assert_engine_code_written(home: Path) -> None:
    """Assert the engine's ``home`` holds the engine's modules as the installed package ships them."""
    shipped = Path(protocol.__file__).parent
    assert {module.name: module.read_bytes() for module in (home / "engine").glob("*.py")} == {
        module.name: module.read_bytes() for module in shipped.glob("*.py")
    }
