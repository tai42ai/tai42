"""Shared helpers of the ``claude_code`` sets: a person signed in, a session of the kind, what its model was asked,
its processes, and what the engine left on the session's home.

A set drives the ``claude_agent_stack`` fixture through the sessions' doors (``tai42_e2e.session_driving``). A
session runs the engine and Claude Code as they ship, their model calls answered by the stack's ``llm_stub``, which
a case scripts with the model's replies. The kind's settings are the deployment's: a case changes one with
``tai42_e2e.restarts.deployment_settings``.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final

from tai42_contract.agent_kinds import KIND_EVENT_NAMES

from tai42_e2e.connections import start_connect
from tai42_e2e.engine_code import bridge_names, protocol
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    TAKE_OVER_DEADLINE,
    events,
    events_named,
    opened,
    person,
    state,
    template,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for, wait_for_async
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, home_disk, workspace_disk
from tai42_e2e_fixtures.scripted_engine.case_slot import case_slot, put_case
from tai42_e2e_fixtures.scripted_engine.written_down import written_down as scripted_written_down

#: The kind's name, and its sign-in connector's id.
CLAUDE_CODE = "claude_code"

#: The deadline of every command the kind runs in a session, where a case waits it out.
EXEC_DEADLINE_SECONDS = 5

#: The setting that bounds every command the kind runs in a session.
EXEC_DEADLINE_SETTING = "TAI_AGENTS_CLAUDE_EXEC_TIMEOUT_SECONDS"


_GATEWAY = "https://gateway.acme.test/models"
_AWS_KEYS = {"aws_access_key_id": "acme-id", "aws_secret_access_key": "acme-secret", "aws_region": "eu-west-1"}
_SERVICE_ACCOUNT = {"google_application_credentials": '{"type": "service_account"}'}
_VERTEX = {**_SERVICE_ACCOUNT, "anthropic_vertex_project_id": "acme-project"}

#: The fields each way requires.
WAY_FIELDS = {
    "api_key": {"anthropic_api_key": "acme"},
    "auth_token": {"anthropic_auth_token": "acme"},
    "setup_token": {"claude_code_oauth_token": "acme"},
    "login": {},
    "bedrock_api_key": {"aws_bearer_token_bedrock": "acme", "aws_region": "eu-west-1"},
    "bedrock_aws_keys": _AWS_KEYS,
    "mantle_aws_keys": _AWS_KEYS,
    "anthropic_aws_api_key": {
        "anthropic_aws_api_key": "acme",
        "anthropic_aws_workspace_id": "acme-workspace",
        "aws_region": "eu-west-1",
    },
    "anthropic_aws_keys": {**_AWS_KEYS, "anthropic_aws_workspace_id": "acme-workspace"},
    "vertex_service_account": {**_VERTEX, "cloud_ml_region": "global"},
    "google_cloud_service_account": {
        **_SERVICE_ACCOUNT,
        "anthropic_google_cloud_project": "acme-project",
        "anthropic_google_cloud_workspace_id": "acme-workspace",
    },
    "foundry_api_key": {"anthropic_foundry_api_key": "acme", "anthropic_foundry_resource": "acme"},
    "foundry_auth_token": {"anthropic_foundry_auth_token": "acme", "anthropic_foundry_resource": "acme"},
    "bedrock_gateway": {"anthropic_bedrock_base_url": _GATEWAY},
    "mantle_gateway": {"anthropic_bedrock_mantle_base_url": _GATEWAY},
    "anthropic_aws_gateway": {"anthropic_aws_base_url": _GATEWAY, "anthropic_aws_workspace_id": "acme-workspace"},
    "vertex_gateway": {
        "anthropic_vertex_base_url": _GATEWAY,
        "anthropic_vertex_project_id": "acme-project",
        "cloud_ml_region": "global",
    },
    "google_cloud_gateway": {
        "anthropic_google_cloud_base_url": _GATEWAY,
        "anthropic_google_cloud_project": "acme-project",
    },
    "foundry_gateway": {"anthropic_foundry_base_url": _GATEWAY},
}


async def connected(api: ApiClient, uniq: Callable[[str], str]) -> ApiClient:
    """``api``'s person holding their own connection of the kind's connector, by its ``api_key`` way."""
    await start_connect(api, CLAUDE_CODE, way="api_key", fields={"anthropic_api_key": uniq("key")})
    return api


async def login_connected(stack: TaiStack, uniq: Callable[[str], str]) -> ApiClient:
    """A person acting through a key of their own, holding their own connection of the kind's connector by the Claude
    sign-in, the ``login`` way."""
    api = person(stack, uniq)
    await start_connect(api, CLAUDE_CODE, way="login")
    return api


#: The binary's login file and its settings file, by their paths on the session's home.
_LOGIN_FILE = ".claude/.credentials.json"
_HOME_SETTINGS_FILE = ".claude/settings.json"

#: How far ahead a placed login's token's date is, in seconds.
_LOGIN_AHEAD_SECONDS = 30 * 24 * 3600


def place_login(stack: TaiStack, session_id: str) -> None:
    """Put a standing login on the session's home, as the binary keeps one: a placeholder token whose date is ahead,
    and no refresh token."""
    ahead = int((time.time() + _LOGIN_AHEAD_SECONDS) * 1000)
    login = {"accessToken": "acme-access", "refreshToken": None, "expiresAt": ahead, "scopes": ["user:inference"]}
    _write_home_file(stack, session_id, _LOGIN_FILE, {"claudeAiOauth": login})


def force_hyperlinks(stack: TaiStack, session_id: str) -> None:
    """Have the session's Claude Code print each address as a terminal hyperlink, by its home's settings."""
    _write_home_file(stack, session_id, _HOME_SETTINGS_FILE, {"env": {"FORCE_HYPERLINK": "1"}})


def _write_home_file(stack: TaiStack, session_id: str, path: str, content: dict[str, Any]) -> None:
    file = session_home(stack, session_id) / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(content))
    file.chmod(0o600)


async def signed_in(stack: TaiStack, uniq: Callable[[str], str]) -> ApiClient:
    """A person acting through a key of their own, holding their own connection of the kind's connector."""
    return await connected(person(stack, uniq), uniq)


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


async def ran_turn(
    stack: TaiStack, uniq: Callable[[str], str], text: str = "hello", **fields: Any
) -> tuple[ApiClient, str, int]:
    """A person's session of a template of ``fields`` that ran one turn of ``text`` to its end: the person's client,
    the session's id and the turn's number."""
    api = await signed_in(stack, uniq)
    session_id = await claude_session(api, uniq, **fields)
    number = await sent_turn(api, session_id, text)
    await turn_ended(api, session_id, number)
    return api, session_id, number


#: A reply of the model's that ends its turn.
DONE: Final = {"content": "done"}

#: The template's settings under which Claude Code runs any command without asking.
BASH_ALLOWED: Final = {"settings": {"permissions": {"allow": ["Bash"]}}}


def tool_call(name: str, **arguments: Any) -> dict[str, Any]:
    """The model's reply that has Claude Code call its tool ``name`` with ``arguments``."""
    return {"tool_call": {"name": name, "arguments": arguments}}


def platform_call(tool: str, **arguments: Any) -> dict[str, Any]:
    """The model's reply that has Claude Code call the platform's tool ``tool`` with ``arguments``."""
    return tool_call(f"{bridge_names.BRIDGE_TOOL_PREFIX}{tool}", **arguments)


def told_results(request: dict[str, Any]) -> list[tuple[str, bool]]:
    """The text and whether it is an error of each tool result the model is told in ``request``'s last message."""
    told: list[tuple[str, bool]] = []
    for block in asked_blocks({"messages": request["messages"][-1:]}):
        if block["type"] == "tool_result":
            content = block["content"]
            text = (
                content
                if isinstance(content, str)
                else "\n".join(part["text"] for part in content if part["type"] == "text")
            )
            told.append((text, bool(block.get("is_error"))))
    return told


async def model_held(llm_stub: LlmStub, count: int = 1) -> None:
    """Wait until ``count`` of the model's replies are held."""

    async def held() -> bool:
        return llm_stub.held_replies == count

    await wait_for_async(held, deadline=SESSION_DEADLINE, message=f"the model never held {count} replies")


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


async def turn_started(
    api: ApiClient, session_id: str, turn: int, *, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The ``turn.started`` of turn ``turn``, once the log holds it."""

    async def logged() -> dict[str, Any] | None:
        started = [frame for frame in await events_named(api, session_id, "turn.started") if frame["turn"] == turn]
        return started[0] if started else None

    return await wait_for_async(logged, deadline=deadline, message=f"session {session_id} never started turn {turn}")


#: The bound of a case that loses its holder: the take-over's own deadline, then a wake and a turn.
TAKE_OVER_CASE_TIMEOUT: Final = TAKE_OVER_DEADLINE + 2 * SESSION_DEADLINE + 60


async def lost_with_its_compute(api: ApiClient, session_id: str, turn: int, llm_stub: LlmStub) -> None:
    """Assert the take-over of a session whose holder was lost while turn ``turn`` ran.

    The compute's holder is the lost worker, so the compute and its engine ended with it. The next holder ended the
    turn ``worker lost`` with its error, the session stays idle, and the next input wakes a compute and runs its turn.
    """
    ended = await turn_ended(api, session_id, turn, deadline=TAKE_OVER_DEADLINE)
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "worker lost")
    errors = [frame["data"] for frame in await events_named(api, session_id, "error") if frame["turn"] == turn]
    assert {"code": "worker_lost", "message": f"turn {turn} was lost with its worker"} in errors
    await state(api, session_id, "idle")
    llm_stub.script([DONE])
    after = await sent_turn(api, session_id, "again")
    assert (await turn_ended(api, session_id, after))["data"]["stopped"] is False


async def kind_events(api: ApiClient, session_id: str, turn: int) -> list[tuple[str, dict[str, Any]]]:
    """The name and the data of each event of the kind's vocabulary the log holds under ``turn``, in order."""
    return [
        (frame["event"], frame["data"])
        for frame in await events(api, session_id)
        if frame["turn"] == turn and frame["event"] in KIND_EVENT_NAMES
    ]


async def error_codes(api: ApiClient, session_id: str, turn: int) -> list[str]:
    """The code of each ``error`` the log holds under ``turn``, in order."""
    return [data["code"] for name, data in await kind_events(api, session_id, turn) if name == "error"]


def session_home(stack: TaiStack, session_id: str) -> Path:
    """The home of ``session_id``, the ``HOME`` each of its commands runs with: the fake provider's home disk of the
    session, on the host."""
    return Path(home_disk(stack.config.env[ROOT_SETTING], session_id))


def session_workspace(stack: TaiStack, session_id: str) -> Path:
    """The workspace of ``session_id``, its commands' working directory: the fake provider's workspace disk of the
    session, on the host."""
    return Path(workspace_disk(stack.config.env[ROOT_SETTING], session_id))


def engine_home(stack: TaiStack, session_id: str) -> Path:
    """Where the engine of ``session_id`` keeps its state, on the host: its folder of the session's home."""
    return session_home(stack, session_id) / ".tai42"


def asked_texts(request: dict[str, Any], role: str = "user") -> list[str]:
    """The text blocks of the ``role`` messages of a model ``request``, in their order: the user's, or those Claude
    Code writes as ``system``."""
    return [block["text"] for block in asked_blocks(request, role) if block["type"] == "text"]


def asked_blocks(request: dict[str, Any], role: str = "user") -> list[dict[str, Any]]:
    """The content blocks of the ``role`` messages of a model ``request``, in their order."""
    blocks: list[dict[str, Any]] = []
    for message in request["messages"]:
        if message["role"] == role:
            content = message["content"]
            blocks += [{"type": "text", "text": content}] if isinstance(content, str) else content
    return blocks


def session_processes(stack: TaiStack, session_id: str) -> list[tuple[int, list[str]]]:
    """The pid and the arguments of each process that runs with the session's home as its ``HOME``."""
    home = f"HOME={session_home(stack, session_id)}".encode()
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        # A process that ended since the listing, or another user's, is none of the session's.
        with contextlib.suppress(FileNotFoundError, ProcessLookupError, PermissionError):
            if home in Path(f"/proc/{entry}/environ").read_bytes().split(b"\0"):
                arguments = Path(f"/proc/{entry}/cmdline").read_bytes().split(b"\0")[:-1]
                found.append((int(entry), [argument.decode() for argument in arguments]))
    return found


def claude_code_arguments(stack: TaiStack, session_id: str) -> list[str]:
    """The arguments the one Claude Code process the session's engine runs now was started with."""
    (arguments,) = [arguments for _, arguments in session_processes(stack, session_id) if _is_claude_code(arguments)]
    return arguments[1:]


def _is_claude_code(arguments: list[str]) -> bool:
    return bool(arguments) and Path(arguments[0]).parts[-2:] == ("_bundled", "claude")


#: How often a case looks for an engine's daemon, which listens within a second of its fork.
_DAEMON_POLL_SECONDS = 0.005


def signal_engine_daemon(stack: TaiStack, session_id: str, signal_number: int) -> None:
    """Send ``signal_number`` to the session's engine daemon as soon as it runs: before it listens, where its start
    is under way."""
    daemon = wait_for(
        lambda: engine_daemon(stack, session_id),
        deadline=SESSION_DEADLINE,
        interval=_DAEMON_POLL_SECONDS,
        message=f"session {session_id} never ran its engine's daemon",
    )
    os.kill(daemon, signal_number)


def engine_daemon(stack: TaiStack, session_id: str) -> int | None:
    """The pid of the session's engine daemon, the one engine process that leads its own group inside a session it
    does not lead; ``None`` while none runs."""
    for pid, arguments in session_processes(stack, session_id):
        if arguments[1:3] != ["-m", "engine.tai_engine"]:
            continue
        # A process that ended since the listing leads nothing.
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            # The fields after the command's closing parenthesis: state, parent, group, session.
            _, _, group, session = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[:4]
            if int(group) == pid != int(session):
                return pid
    return None


def assert_engine_code_written(home: Path) -> None:
    """Assert the engine's ``home`` holds the engine's modules as the installed package ships them."""
    shipped = Path(protocol.__file__).parent
    assert {module.name: module.read_bytes() for module in (home / "engine").glob("*.py")} == {
        module.name: module.read_bytes() for module in shipped.glob("*.py")
    }


# --- The scripted engine, for the cases no act on the real engine reaches -------------------------

#: The scripts the sets' engines play.
ENGINE_SCRIPTS = Path(__file__).with_name("engine_scripts")

#: The script that plays in each turn the steps its input names; its docstring says which.
PLAYS_EACH_INPUT = ENGINE_SCRIPTS / "plays_each_input.py"


def play(stack: TaiStack, case_script: Path) -> None:
    """Have every engine ``stack`` starts from now on play ``case_script``."""
    put_case(case_slot(Path(stack.resources.storage_root)), case_script)


async def playing(stack: TaiStack, uniq: Callable[[str], str], **fields: Any) -> tuple[ApiClient, str]:
    """A person signed in, and an opened session of theirs whose engine plays each input; ``fields`` its template's."""
    api = await signed_in(stack, uniq)
    play(stack, PLAYS_EACH_INPUT)
    return api, await claude_session(api, uniq, **fields)


def steps(turn: Sequence[dict[str, Any]] = (), after: Sequence[dict[str, Any]] = ()) -> str:
    """The input text that has ``plays_each_input.py`` play ``turn`` in the input's turn and ``after`` past its end."""
    return json.dumps({"turn": list(turn), "after": list(after)})


def engine_tool_results(count: int, size: int) -> list[dict[str, Any]]:
    """The steps of ``count`` results of the engine's own tool calls, each ``size`` characters long."""
    return [
        {
            "event": "tool.result",
            "data": {"call_id": f"toolu_{n}", "name": "Read", "ok": True, "result": str(n) * size, "error": None},
        }
        for n in range(count)
    ]


async def played(
    api: ApiClient, session_id: str, turn: Sequence[dict[str, Any]] = (), after: Sequence[dict[str, Any]] = ()
) -> int:
    """Run an input's turn whose engine plays ``turn``, then ``after``, to its ``turn.ended``; the turn's number."""
    number = await sent_turn(api, session_id, steps(turn, after))
    await turn_ended(api, session_id, number)
    return number


async def written_down(home: Path, record: str, count: int) -> list[dict[str, Any]]:
    """The lines of ``record`` a script wrote on the engine's ``home``, in order, once ``count`` are written."""
    return await scripted_written_down(home, record, count, deadline=SESSION_DEADLINE)


async def starts(home: Path, count: int) -> list[dict[str, Any]]:
    """The ``engine_id``, ``options`` and ``remote_control`` of each start of ``stays_up.py`` on the engine's
    ``home``, in order, once ``count`` are written; each has placed its credential file by then."""
    return await written_down(home, "starts", count)
