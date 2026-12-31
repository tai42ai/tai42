"""A code tool, Python functions its owner writes, served as an MCP server from the owner's sandbox, on the real docker
provider with the published command image:

- the module's public functions are the tools, described by their hints and docstrings;
- it runs in its owner's sandbox whoever calls, one process per replica and a child per call, given nothing of the
  platform's or the caller's; a call that fails, prints or dies leaves the next one served;
- its packages are the ones its save locked, its accounts its owner's own;
- an edit of the code starts it anew, and one of its profile or its name starts nothing; what uses a function an edit
  drops fails until an edit brings it back;
- a share, a disable, a change of owner, a delete and the end of its owner's account decide who calls it and as whom;
- a restored one is served as it was saved, with its code and its packages;
- the command line makes, reads and edits one;
- a call is timed beside one of a server by command, each figure a property of the case in the run's report.
"""

from __future__ import annotations

import asyncio
import functools
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.connections import connect_shared, connector_directory, disconnect_all, start_connect
from tai42_e2e.keys import provision_human
from tai42_e2e.manifests import KEYED_CONNECTOR
from tai42_e2e.principals import display_name_of, remove_principal
from tai42_e2e.seeded_records import seed_sandbox_profile, seed_variable
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_refusal, cli_text, run_tai, table_fields
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.tool_calls import wait_served
from tai42_e2e.topology import Infra

from ._code_tool_support import (
    CODE_TOOL_TYPE,
    ECHO,
    PACKAGE,
    PACKAGE_CODE,
    PACKAGE_VERSIONS,
    connect,
    definition_of,
    edit,
    make_code_tool,
    make_preset,
    medians_in_turns,
    preset_reads,
    record_figures,
)
from ._command_support import (
    SHORT_IDLE_SECONDS,
    Move,
    api_of,
    ask,
    asleep,
    booted_docker_command_stack,
    call_refusal,
    command_body,
    kept,
    make_connector,
    sandbox_host,
    sandbox_of,
    served,
    transferred,
)

pytestmark = [
    pytest.mark.needs(
        "kind:connectors", "kind:identity", "mutable", "store", "topology:replicas", "process", "helper:docker-engine"
    ),
    pytest.mark.timeout(900),
]

#: Says where a call runs, and keeps files in its directory.
_PLACE = """
import os
import socket
from pathlib import Path
from typing import Any

calls = 0


def where() -> dict[str, Any]:
    global calls
    calls += 1
    return {
        "host": socket.gethostname(),
        "process": os.getppid(),
        "child": os.getpid(),
        "calls": calls,
        "cwd": str(Path.cwd()),
        "module": __file__,
        "home": str(Path.home()),
        "files": sorted(str(path) for path in Path().rglob("*") if path.is_file()),
        "beside": sorted(os.listdir("..")),
        "environment": dict(os.environ),
    }


def write(path: str, text: str) -> dict[str, bool]:
    Path(path).write_text(text)
    return {"written": True}


def read(path: str) -> dict[str, str | None]:
    kept = Path(path)
    return {"text": kept.read_text() if kept.exists() else None}
"""

#: Reads the accounts a call is given.
_ACCOUNTS = """
from typing import Any

from tai42_code_tool import connections


def given() -> dict[str, Any]:
    return {name: {"token": each.access_token, "fields": each.fields} for name, each in connections.items()}
"""

_RESULT_BOUND = 1024 * 1024

#: How many calls each figure is the median of.
_TIMED_CALLS = 10

# The two parts of the bound of a save's prepare command. A sandbox's idle time starts at the latest moment a command
# may run to, so their sum and the idle time together lie inside the wait for its sleep.
_CREATE_SECONDS = 15
_PROBE_SECONDS = 30


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_command_stack(
        infra,
        tmp_path_factory.mktemp("code-docker"),
        TAI_SANDBOX_CREATE_TIMEOUT_SECONDS=str(_CREATE_SECONDS),
        TAI_MCP_MCP_PROBE_TIMEOUT=str(_PROBE_SECONDS),
    )


# -- helpers ---------------------------------------------------------------------------------------


async def _keyed(stack: TaiStack, person: SeededKey, value: str) -> None:
    """Connect ``person`` to the installed connector whose account is one key, theirs ``value``."""
    await start_connect(api_of(stack, person), KEYED_CONNECTOR, way="key", fields={"e2e_api_key": value})


def _account(value: str) -> dict[str, Any]:
    """What :data:`_ACCOUNTS` reads of the account ``value``."""
    return {KEYED_CONNECTOR: {"token": None, "fields": {"e2e_api_key": value}}}


# -- which functions are tools ---------------------------------------------------------------------


async def test_the_module_s_public_functions_are_the_tools_described_by_their_hints_and_docstrings(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    code = '''
    import asyncio
    from dataclasses import dataclass
    from textwrap import dedent


    @dataclass
    class Measure:
        width: int
        unit: str


    def measure(width: int, unit: str = "mm") -> Measure:
        """Measure a thing.

        A second paragraph the tool does not carry.

        Args:
            width: How wide it is.
        """
        return Measure(width, _unit(unit))


    def _unit(unit: str) -> str:
        return unit.strip()


    def later(value: str) -> dict:
        return {"bound": "first"}


    async def slowly(value) -> dict:
        await asyncio.sleep(0)
        return {"value": value}


    def later(value: str) -> dict:
        return {"bound": "last"}
    '''
    tool = await make_code_tool(stack, uniq, owner, definition_of(code))

    # A name keeps the place it was first bound at.
    assert tool.functions == ("measure", "later", "slowly")
    async with stack.mcp(auth=owner.token) as mcp:
        listed = {each.name: each for each in await mcp.list_tools()}
    assert {name for name in listed if name.startswith(f"{tool.name}__")} == {
        tool.served(function) for function in tool.functions
    }
    measure = listed[tool.served("measure")]
    assert "Measure a thing." in (measure.description or "")
    assert "second paragraph" not in (measure.description or "")
    schema = measure.inputSchema
    assert (schema["required"], schema["properties"]["width"]["type"]) == (["width"], "integer"), schema
    assert schema["properties"]["width"]["description"] == "How wide it is.", schema
    assert schema["properties"]["unit"]["default"] == "mm", schema

    assert await ask(stack, tool.served("measure"), owner.token, width=3) == {"width": 3, "unit": "mm"}
    assert await ask(stack, tool.served("later"), owner.token, value="x") == {"bound": "last"}
    for value in ("text", 3, [1, None]):
        assert await ask(stack, tool.served("slowly"), owner.token, value=value) == {"value": value}
    assert "depth" in await call_refusal(stack, tool.served("measure"), owner.token, width=3, depth=1)


# -- where a call runs -----------------------------------------------------------------------------


async def test_it_runs_in_its_owner_s_sandbox_whoever_calls_one_process_per_replica_and_a_child_per_call(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    tool = await make_code_tool(stack, uniq, owner, definition_of(_PLACE), sharees=[sharee])
    where = tool.served("where")
    ran = [
        await ask(stack, where, caller.token, replica_port=port)
        for port in (stack.port_a, stack.port_b)
        for caller in (owner, sharee)
    ]

    assert {each["host"] for each in ran} == {await sandbox_host(owner.owner_id)}
    assert await sandbox_of(sharee.owner_id) is None
    processes = [each["process"] for each in ran]
    assert processes[0] == processes[1] != processes[2] == processes[3]
    assert len({each["child"] for each in ran}) == len(ran)
    # What a call leaves in the module goes with the call.
    assert [each["calls"] for each in ran] == [1] * len(ran)

    first = ran[0]
    assert (first["cwd"], first["home"]) == (f"/workspace/{CODE_TOOL_TYPE}/{tool.id}", "/home/sandbox")
    assert first["files"] == []
    # The directory the save ran in went with the save.
    own, files, prepared = first["beside"]
    assert own == tool.id
    assert re.fullmatch(rf"{re.escape(tool.id)}\.files-[0-9a-f]{{64}}", files)
    assert re.fullmatch(rf"{re.escape(tool.id)}\.prepared-[0-9a-f]{{64}}", prepared)
    places = f"/workspace/{CODE_TOOL_TYPE}"
    assert first["module"] == f"{places}/{files}/tool.py"
    assert first["environment"]["PYTHONPATH"] == f"{places}/{files}:{places}/{prepared}"
    platform = {name for name in first["environment"] if name.startswith("TAI")}
    assert platform == {"TAI42_CODE_TOOL_RESULT_MAX_BYTES"}
    values = " ".join(first["environment"].values())
    for told in (owner.token, sharee.token, sharee.owner_id, stack.base_url()):
        assert told not in values

    # A file it keeps is there for its next call, on either replica, and for the owner's other servers.
    await ask(stack, tool.served("write"), sharee.token, replica_port=stack.port_a, path="kept.txt", text="kept")
    assert await ask(stack, tool.served("read"), owner.token, replica_port=stack.port_b, path="kept.txt") == {
        "text": "kept"
    }
    name = uniq("cmd")
    beside = await make_connector(api_of(stack, owner), command_body(name))
    await start_connect(api_of(stack, owner), beside, way="connect")
    await served(stack, f"{name}__read", owner.token)
    path = f"{first['cwd']}/kept.txt"
    assert await ask(stack, f"{name}__read", owner.token, path=path) == {"text": "kept"}


async def test_a_call_that_fails_prints_or_dies_leaves_the_process_serving_the_next(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    code = """
    import json
    import os
    import signal
    import subprocess
    import time
    from pathlib import Path


    def process() -> dict[str, int]:
        return {"process": os.getppid()}


    def fails(text: str) -> dict:
        return _refuse(text)


    def _refuse(text: str) -> dict:
        json.loads("{}")
        raise LookupError(text)


    def fails_inside() -> dict:
        return json.loads("no JSON")


    def prints() -> dict[str, bool]:
        print('{"jsonrpc": "2.0"}', flush=True)
        subprocess.run(["echo", "a child's line"], check=True)
        return {"printed": True}


    def answers(size: int) -> str:
        return "x" * size


    def dies() -> None:
        os.kill(os.getpid(), signal.SIGKILL)


    def meets(mine: str, theirs: str) -> dict[str, bool]:
        Path(mine).touch()
        ends = time.monotonic() + 60
        while not Path(theirs).exists() and time.monotonic() < ends:
            time.sleep(0.1)
        return {"met": Path(theirs).exists()}
    """
    definition = definition_of(code)
    lines = definition["code"].splitlines()
    tool = await make_code_tool(stack, uniq, owner, definition)
    before = await ask(stack, tool.served("process"), owner.token)

    def line(text: str) -> int:
        return lines.index(text) + 1

    async def refusal(function: str, **arguments: Any) -> str:
        return await call_refusal(stack, tool.served(function), owner.token, **arguments)

    raised = f"LookupError: no such thing (tool.py line {line('    raise LookupError(text)')} in _refuse)"
    assert raised in await refusal("fails", text="no such thing")
    # The innermost line named is the module's own, not the library's under it.
    inside = await refusal("fails_inside")
    assert "JSONDecodeError: " in inside, inside
    assert f"(tool.py line {line('    return json.loads("no JSON")')} in fails_inside)" in inside, inside
    assert await ask(stack, tool.served("prints"), owner.token) == {"printed": True}
    assert re.search(
        rf"the result is \d+ bytes; the bound is {_RESULT_BOUND}\b", await refusal("answers", size=_RESULT_BOUND)
    )
    assert "dies ended before it answered" in await refusal("dies")

    # Each waits for what the other writes, so one after the other neither would meet.
    met = await asyncio.gather(
        *(
            ask(stack, tool.served("meets"), owner.token, mine=mine, theirs=theirs)
            for mine, theirs in (("one", "two"), ("two", "one"))
        )
    )
    assert met == [{"met": True}, {"met": True}]
    assert await ask(stack, tool.served("process"), owner.token) == before


async def test_the_packages_are_the_ones_the_save_locked(stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner = person_key(stack, uniq)
    first, second = [definition_of(PACKAGE_CODE, packages=[f"{PACKAGE}=={version}"]) for version in PACKAGE_VERSIONS]
    tool = await make_code_tool(stack, uniq, owner, first)
    for port in (stack.port_a, stack.port_b):
        assert await ask(stack, tool.served("version"), owner.token, replica_port=port) == {
            "version": PACKAGE_VERSIONS[0]
        }

    await edit(stack, owner, tool, definition=second)
    for port in (stack.port_a, stack.port_b):
        assert await ask(stack, tool.served("version"), owner.token, replica_port=port) == {
            "version": PACKAGE_VERSIONS[1]
        }


# -- the owner's accounts --------------------------------------------------------------------------


async def test_the_code_is_given_its_owner_s_own_account_and_nobody_else_s(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = stack.api()
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    for person in (owner, sharee):
        await _keyed(stack, person, f"{person.owner_id}-value")
    definition = definition_of(_ACCOUNTS, connections=[KEYED_CONNECTOR])
    tool = await make_code_tool(stack, uniq, owner, definition, sharees=[sharee])
    for caller in (owner, sharee):
        assert await ask(stack, tool.served("given"), caller.token) == _account(f"{owner.owner_id}-value")

    await disconnect_all(api_of(stack, owner), KEYED_CONNECTOR, owner.owner_id)
    unserved = f"{tool.display_name} cannot use {KEYED_CONNECTOR}: {owner.owner_id} has no usable connection for it"
    for caller in (owner, sharee):
        assert unserved in await call_refusal(stack, tool.served("given"), caller.token)
    # The deployment's shared account, which the owner's own tools use, is none of the owner's own.
    sharer, session = await provision_human(stack, root, uniq, role="admin")
    sharer_api = root.with_token(session)
    await connect_shared(sharer_api, KEYED_CONNECTOR, "key", {"e2e_api_key": "shared-value"})
    try:
        assert unserved in await call_refusal(stack, tool.served("given"), owner.token)
    finally:
        await disconnect_all(sharer_api, KEYED_CONNECTOR, sharer)

    await _keyed(stack, owner, "replaced-value")
    assert await ask(stack, tool.served("given"), sharee.token) == _account("replaced-value")
    await edit(stack, owner, tool, definition=definition_of(_ACCOUNTS))
    assert await ask(stack, tool.served("given"), sharee.token) == {}


# -- an edit ---------------------------------------------------------------------------------------


async def test_an_edit_of_the_code_serves_the_new_functions_and_keeps_the_files_and_the_connections(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    tool = await make_code_tool(stack, uniq, owner, definition_of(_PLACE), sharees=[sharee])
    await ask(stack, tool.served("write"), owner.token, path="kept.txt", text="kept")

    code = """
    from pathlib import Path


    def recall() -> dict[str, str]:
        return {"text": Path("kept.txt").read_text()}
    """
    await edit(stack, owner, tool, definition=definition_of(code))

    for caller in (owner, sharee):
        await wait_served(stack, tool.served("recall"), token=caller.token)
        assert await ask(stack, tool.served("recall"), caller.token) == {"text": "kept"}
        gone = await call_refusal(stack, tool.served("where"), caller.token)
        assert f"unknown tool: {tool.served('where')}" in gone, gone


@pytest.mark.needs("kind:versioning")
async def test_a_preset_over_a_function_an_edit_drops_fails_until_an_edit_brings_it_back(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    both = definition_of(ECHO + _PLACE)
    tool = await make_code_tool(stack, uniq, owner, both, sharees=[sharee])
    echo, presets = tool.served("echo"), {owner: uniq("own"), sharee: uniq("theirs")}
    for person, preset in presets.items():
        await make_preset(stack, person, preset, echo)
        assert await ask(stack, preset, person.token, text="saved") == {"text": "saved"}

    await edit(stack, owner, tool, definition=definition_of(_PLACE))

    for person, preset in presets.items():
        await preset_reads(stack, person, preset, f"its base tool {echo!r} is not a registered tool")
        for name in (echo, preset):
            assert f"unknown tool: {name}" in await call_refusal(stack, name, person.token, text="saved")
        await ask(stack, tool.served("where"), person.token)

    await edit(stack, owner, tool, definition=both)
    for person, preset in presets.items():
        await preset_reads(stack, person, preset, None)
        await wait_served(stack, preset, token=person.token)
        assert await ask(stack, preset, person.token, text="again") == {"text": "again"}


async def test_an_edit_of_the_name_or_the_profile_starts_nothing_and_an_idle_tool_wakes_with_its_files(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, first, second = person_key(stack, uniq), uniq("profile"), uniq("profile")
    for profile in (first, second):
        seed_sandbox_profile(stack, profile, owner=owner.owner_id, idle_seconds=SHORT_IDLE_SECONDS)
    tool = await make_code_tool(stack, uniq, owner, definition_of(_PLACE), sandbox_profile=first)
    before = await ask(stack, tool.served("where"), owner.token)
    assert before["host"] == await sandbox_host(owner.owner_id, first)
    await ask(stack, tool.served("write"), owner.token, path="kept.txt", text="kept")
    await asleep(owner.owner_id, first)

    renamed = uniq("renamed")
    await edit(stack, owner, tool, name=renamed, description="Says where it runs.")
    await wait_served(stack, f"{renamed}__where", token=owner.token)
    old = await call_refusal(stack, tool.served("where"), owner.token)
    assert f"unknown tool: {tool.served('where')}" in old, old
    assert await sandbox_of(owner.owner_id, first) is None

    woken = await ask(stack, f"{renamed}__where", owner.token)
    assert (woken["host"] != before["host"], woken["cwd"]) == (True, before["cwd"])
    assert await ask(stack, f"{renamed}__read", owner.token, path="kept.txt") == {"text": "kept"}

    await edit(stack, owner, tool, sandbox_profile=second)
    assert await sandbox_of(owner.owner_id, second) is None
    moved = await ask(stack, f"{renamed}__where", owner.token)
    assert moved["host"] == await sandbox_host(owner.owner_id, second)
    # The files stay in the sandbox that saved them.
    assert await ask(stack, f"{renamed}__read", owner.token, path="kept.txt") == {"text": None}
    await edit(stack, owner, tool, sandbox_profile=first)
    assert await ask(stack, f"{renamed}__read", owner.token, path="kept.txt") == {"text": "kept"}


# -- who calls it ----------------------------------------------------------------------------------


async def test_a_share_a_disable_and_a_delete_decide_who_calls_it(stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    api, tool = api_of(stack, owner), await make_code_tool(stack, uniq, owner, definition_of(ECHO))
    echo = tool.served("echo")

    async def refused(caller: SeededKey) -> bool:
        return f"unknown tool: {echo}" in await call_refusal(stack, echo, caller.token, text="called")

    assert await refused(sharee)
    await api.post(f"{tool.path}/share", json={"with": [sharee.owner_id]})
    # A tool in one's reach is called over a connection of one's own.
    await wait_served(stack, echo, token=sharee.token)
    unconnected = await call_refusal(stack, echo, sharee.token, text="called")
    assert f"you have no connection for {tool.display_name}: connect it" in unconnected
    await connect(stack, tool, sharee)
    assert await ask(stack, echo, sharee.token, text="called") == {"text": "called"}

    await api.post(f"{tool.path}/unshare")
    assert await refused(sharee)
    assert await ask(stack, echo, owner.token, text="called") == {"text": "called"}
    await api.post(f"{tool.path}/share", json={"with": [sharee.owner_id]})
    await wait_served(stack, echo, token=sharee.token)
    assert await ask(stack, echo, sharee.token, text="called") == {"text": "called"}

    # An administrator disables a private connector alone; its owner shares it again while it is disabled.
    await api.post(f"{tool.path}/unshare")
    await act_on_team_thing(stack.api(), "connectors", tool.id, "disable")
    await api.post(f"{tool.path}/share", json={"with": [sharee.owner_id]})
    for caller in (owner, sharee):
        assert await refused(caller)
    await act_on_team_thing(stack.api(), "connectors", tool.id, "enable")
    await wait_served(stack, echo, token=sharee.token)
    assert await ask(stack, echo, sharee.token, text="called") == {"text": "called"}

    assert await api.delete(tool.path) == {"revoked_connections": 2}
    for caller in (owner, sharee):
        assert await refused(caller)


@pytest.mark.needs("kind:versioning")
async def test_the_delete_at_its_owner_s_end_takes_the_tool_and_its_sandbox_and_fails_what_uses_it(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, owner, sharee = stack.api(), person_key(stack, uniq), person_key(stack, uniq)
    tool = await make_code_tool(stack, uniq, owner, definition_of(ECHO), sharees=[sharee])
    echo, preset = tool.served("echo"), uniq("theirs")
    await make_preset(stack, sharee, preset, echo)
    assert await ask(stack, preset, sharee.token, text="saved") == {"text": "saved"}
    assert await sandbox_of(owner.owner_id) is not None

    await remove_principal(root, owner.owner_id, owned="delete")

    assert tool.id not in await connector_directory(root)
    assert await sandbox_of(owner.owner_id) is None
    await preset_reads(stack, sharee, preset, f"tool {echo} does not exist (deleted)")
    for name in (echo, preset):
        assert f"unknown tool: {name}" in await call_refusal(stack, name, sharee.token, text="saved")


@pytest.mark.parametrize("move", [transferred, kept], ids=["transfer", "keep"])
async def test_a_moved_tool_runs_at_once_in_its_new_owner_s_sandbox_with_their_account(
    stack: TaiStack, uniq: Callable[[str], str], move: Move
) -> None:
    former = person_key(stack, uniq)
    await _keyed(stack, former, "former-value")
    definition = definition_of(_PLACE + _ACCOUNTS, connections=[KEYED_CONNECTOR])
    tool = await make_code_tool(stack, uniq, former, definition, runs_as=former.key_id)
    assert await ask(stack, tool.served("given"), former.token) == _account("former-value")
    written = await api_of(stack, former).get(tool.path)

    owner = await move(stack, former, [("connectors", tool.id)], person_key(stack, uniq))
    owner_api = api_of(stack, owner)
    await connect(stack, tool, owner)

    view = await owner_api.get(tool.path)
    assert (view["name"], view["definition"]["code"]) == (tool.name, definition["code"])
    assert [each["id"] for each in view["definition"]["connections"]] == [KEYED_CONNECTOR]
    assert (view["source"]["owner"], view["source"]["runs_as"]) == (owner.owner_id, None)
    assert view["tools"] == written["tools"]
    owner_name = await display_name_of(stack.api(), owner.owner_id)
    unserved = f"{tool.display_name} cannot use {KEYED_CONNECTOR}: {owner_name} has no usable connection for it"
    assert unserved in await call_refusal(stack, tool.served("where"), owner.token)
    await _keyed(stack, owner, "owner-value")
    try:
        assert await ask(stack, tool.served("given"), owner.token) == _account("owner-value")
        ran = await ask(stack, tool.served("where"), owner.token)
        assert ran["host"] == await sandbox_host(owner.owner_id)
    finally:
        await disconnect_all(owner_api, KEYED_CONNECTOR, owner.owner_id)


# -- a restore -------------------------------------------------------------------------------------


@pytest.mark.needs("setting:router:backup")
async def test_a_restored_tool_is_served_with_the_code_and_the_packages_it_was_saved_with(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, owner = stack.api(), person_key(stack, uniq)
    api = api_of(stack, owner)
    saved, later = [definition_of(PACKAGE_CODE, packages=[f"{PACKAGE}=={version}"]) for version in PACKAGE_VERSIONS]
    tool = await make_code_tool(stack, uniq, owner, saved)
    stored = await api.get(tool.path)
    exported = await root.request_raw("POST", "/api/backup/export", json={"sections": ["connectors"]})
    assert exported.status_code == 200, exported.text
    # Another save's files then stand on the owner's disk beside the first's.
    await edit(stack, owner, tool, definition=later)
    assert await ask(stack, tool.served("version"), owner.token) == {"version": PACKAGE_VERSIONS[1]}
    await api.delete(tool.path)

    body = {"document": exported.json(), "sections": ["connectors"]}
    restored = await root.post("/api/backup/import", json=body)

    # Its record and its listing.
    assert restored["sections"]["connectors"]["created"] == 2, restored
    again = await api.get(tool.path)
    for field in ("name", "definition", "tools"):
        assert again[field] == stored[field], field
    await connect(stack, tool, owner)
    for port in (stack.port_a, stack.port_b):
        assert await ask(stack, tool.served("version"), owner.token, replica_port=port) == {
            "version": PACKAGE_VERSIONS[0]
        }


# -- the command line ------------------------------------------------------------------------------


@pytest.mark.needs("cli", "files")
async def test_the_command_line_makes_reads_and_edits_a_code_tool(
    stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    owner, name, used = person_key(stack, uniq), uniq("code"), uniq("used")
    api = api_of(stack, owner)
    used_id = await make_connector(api, command_body(used))
    variable, profile = uniq("var").upper(), uniq("profile")
    seed_variable(stack, variable, "kept", owner=owner.owner_id)
    seed_sandbox_profile(stack, profile, owner=owner.owner_id, idle_seconds=600)
    module = tmp_path / "tool.py"
    module.write_text(definition_of(PACKAGE_CODE)["code"])
    tai = functools.partial(run_tai, stack.origin(stack.port_a), owner.token, tmp_path)
    connectors = functools.partial(tai, "connectors", json_flag=False)

    types = {each["id"]: each for each in cli_json(tai("connectors", "types"))}
    code_tool = types[CODE_TOOL_TYPE]
    assert (code_tool["label"], code_tool["credential"]["kinds"]) == ("Code tool (Python)", ["none"])

    add = ("add", name, "--type", CODE_TOOL_TYPE, "--display-name", "Version teller", "--no-credential")
    refused = connectors(*add, "--set", f"code=@{module}")
    assert refused.stderr.startswith("Starting Version teller…\n"), refused.stderr
    refused.stderr = refused.stderr.removeprefix("Starting Version teller…\n")
    assert cli_refusal(refused, 400) == (
        f"Version teller did not start: ModuleNotFoundError: No module named '{PACKAGE}' (tool.py line 1)"
    )

    line = f"{PACKAGE}=={PACKAGE_VERSIONS[0]}"
    fields = [f"code=@{module}", f"packages={line}", f"connections={used}", f"variables={variable}"]
    sets = [part for field in fields for part in ("--set", field)]
    added = connectors(*add, *sets, "--profile", profile, "--runs-as", owner.key_id)
    printed = table_fields(cli_text(added))
    assert (printed["name"], printed["display_name"]) == (name, "Version teller"), printed
    assert added.stderr == "Starting Version teller…\n"

    read = cli_json(tai("connectors", "get", name))
    assert read == await api.get(f"/api/connectors/{printed['id']}")
    definition = read["definition"]
    assert (definition["code"], definition["packages"]) == (module.read_text(), [line])
    assert [each["id"] for each in definition["connections"]] == [used_id]
    assert [each["name"] for each in definition["variables"]] == [variable]
    assert (read["source"]["sandbox_profile"], read["source"]["runs_as"]) == (profile, owner.key_id)
    assert PACKAGE in cli_text(connectors("get", name))

    quiet = connectors("edit", name, "--unset", "variables", "--unset", "runs-as", "--unset", "profile")
    cli_text(quiet)
    assert "Starting" not in quiet.stderr, quiet.stderr
    module.write_text(definition_of(ECHO)["code"])
    started = connectors("edit", name, "--set", f"code=@{module}", "--unset", "packages", "--unset", "connections")
    cli_text(started)
    assert started.stderr == "Starting Version teller…\n"

    read = await api.get(f"/api/connectors/{printed['id']}")
    assert {key: value for key, value in read["definition"].items() if value} == {"code": module.read_text()}
    assert (read["source"]["sandbox_profile"], read["source"]["runs_as"]) == (None, None)
    await start_connect(api, printed["id"], way="connect")
    await wait_served(stack, f"{name}__echo", token=owner.token)
    assert await ask(stack, f"{name}__echo", owner.token, text="called") == {"text": "called"}


# -- what it costs ---------------------------------------------------------------------------------


async def test_a_call_is_timed_with_no_account_and_with_one_beside_a_command_server_s(
    stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    owner = person_key(stack, uniq)
    await _keyed(stack, owner, "timed-value")
    name = uniq("cmd")
    command = await make_connector(api_of(stack, owner), command_body(name))
    await start_connect(api_of(stack, owner), command, way="connect")
    await served(stack, f"{name}__where", owner.token)
    calls = {"command_call": f"{name}__where"}
    for label, connections in (("call", []), ("call_with_an_account", [KEYED_CONNECTOR])):
        tool = await make_code_tool(stack, uniq, owner, definition_of(_ACCOUNTS, connections=connections))
        calls[label] = tool.served("given")
    # The first call starts a process; the figures are of the calls after it.
    for called in calls.values():
        await ask(stack, called, owner.token)
    acts = {label: functools.partial(ask, stack, called, owner.token) for label, called in calls.items()}
    record_figures(record_property, await medians_in_turns(acts, _TIMED_CALLS))
