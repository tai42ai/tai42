"""What an edit of a custom connector leaves of its server's process on a worker.

The edit, its write and the re-mount are the product's; the records and the kept listing are in memory. An edit
that takes no new listing leaves the process serving, and one that takes a new one ends it.
"""

from __future__ import annotations

import ast
import asyncio
import json
import posixpath
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import mcp.types
import pytest
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_kit.time_testing import poll_until

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.app.lifecycle import mcp_probe, mcp_reload
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.connectors import command_requests, fleet, managed_listing, mounted_servers, token_injection
from tai42_skeleton.connectors.command_server import call_meta
from tai42_skeleton.connectors.command_server.process_call import end_server_processes
from tai42_skeleton.connectors.custom import command_record, create, edit, ownership, save
from tai42_skeleton.connectors.custom.create import ConnectorCreate, create_connector
from tai42_skeleton.connectors.custom.edit import ConnectorEdit, edit_connector
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import owner_write
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_call_wrapper

from ..._fakes.no_arguments_input_model import NO_ARGUMENTS_SCHEMA, no_arguments_input_model
from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.resolved_connection import resolved_connection
from ..conftest import CID
from ..custom._records import custom_record
from ._servers import WRITTEN
from ._uv_session import UvSession
from .conftest import CommandSandbox, Deployment, RecordingSession, profile_of

_CODE = "def where() -> str:\n    return 'here'\n"
_LINE_SERVER = str(Path(__file__).with_name("_line_server.py"))


class _Worker:
    """One worker serving one custom connector, its record and its kept listing."""

    def __init__(self, app: TaiMCP, provider: CommandSandbox) -> None:
        self.app = app
        self.provider = provider
        self.record: CustomConnectorRecord | None = None
        self.kept: KeptListing | None = None
        self.listings_kept = 0
        self.before_the_remount: Callable[[], Awaitable[None]] | None = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        yield SimpleNamespace(conn=None)

    async def read(self, _connector_id: str, **_: Any) -> CustomConnectorRecord | None:
        return self.record

    async def write(self, _conn: object, record: CustomConnectorRecord) -> CustomConnectorRecord:
        self.record = record
        return record

    async def keep(self, title: str, connector_id: str, tools: Sequence[mcp.types.Tool], **_: Any) -> KeptListing:
        self.listings_kept += 1
        self.kept = KeptListing(title, connector_id, list(tools), WRITTEN + timedelta(seconds=self.listings_kept))
        return self.kept

    async def listings(self, *_: Any, **__: Any) -> list[KeptListing]:
        return [] if self.kept is None else [self.kept]

    async def listing(self, _title: str) -> KeptListing | None:
        return self.kept

    async def edit(self, **fields: Any) -> None:
        assert self.record is not None
        await edit_connector(self.record.connector_id, ConnectorEdit.model_validate(fields))

    async def call(self) -> str:
        """Call the server's tool as the worker serves it now; the text of its answer."""
        [server] = self.app._mounted_servers.values()
        answered = await mcp_tool_call_wrapper(
            server.config, "where", no_arguments_input_model(), {}, advertised_schema=NO_ARGUMENTS_SCHEMA
        )
        return str(answered)

    def running(self) -> list[int]:
        """The processes running, by their place in the order they were started in."""
        sessions = [session for session in self.provider.sessions.values() if isinstance(session, RecordingSession)]
        started = [process for session in sessions for process in session.processes]
        return [place for place, process in enumerate(started) if process.running]


@pytest.fixture
async def worker(
    process_app_with_empty_manifest: TaiMCP,
    deployment: Deployment,
    provider: CommandSandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Worker]:
    app = process_app_with_empty_manifest
    worker = _Worker(app, provider)
    monkeypatch.setattr(app, "serving_loop", instance.app.serving_loop)
    monkeypatch.setattr(instance, "_app", app)
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", provider)
    monkeypatch.setattr(app, "_refresh_manifest_mcp", lambda: None)
    monkeypatch.setattr(app, "_mounted_servers", {})
    monkeypatch.setattr(app, "_mcp_bound_listed_at", {})
    monkeypatch.setattr(mcp_health, "_HEALTH", {})
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(owner_write, "record_held", lambda _kind, _name: nullcontext())

    for module in (create, edit):
        monkeypatch.setattr(module, "require_connector_store", lambda: None)
        monkeypatch.setattr(module, "record_transaction", worker.transaction)
        monkeypatch.setattr(module, "keep_listing", worker.keep)
    monkeypatch.setattr(create, "create_custom_connector", worker.write)
    monkeypatch.setattr(edit, "replace_custom_connector", worker.write)
    monkeypatch.setattr(save, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(save, "_check_variables_in_reach", AsyncMock())
    monkeypatch.setattr(edit, "_still_used", AsyncMock(return_value=[]))
    monkeypatch.setattr(edit, "_rename_overlay", AsyncMock())
    monkeypatch.setattr(edit, "_drop_overlay", AsyncMock())
    for module in (ownership, mounted_servers, command_record):
        monkeypatch.setattr(module, "read_custom_connector", worker.read)
    for module in (edit, mounted_servers):
        monkeypatch.setattr(module, "read_connector_listings", worker.listings)
        monkeypatch.setattr(module, "read_mounted_settings", AsyncMock(return_value=[]))
    for module in (managed_listing, mcp_probe, command_requests):
        monkeypatch.setattr(module, "read_kept_listing", worker.listing)
    for module in (mounted_servers, managed_listing, mcp_probe, mcp_reload):
        monkeypatch.setattr(module, "listing_store_configured", lambda: True)
    monkeypatch.setattr(command_requests, "_read_record", command_record.read_command_server_record)

    async def resolve(connector_id: str, *_: Any, **__: Any) -> Any:
        return resolved_connection(CID, connector_id, enabled_sub_services=["default"])

    monkeypatch.setattr(token_injection, "resolve_connection", resolve)
    monkeypatch.setattr(token_injection, "note_connection_used", lambda _resolved: None)
    monkeypatch.setattr(call_meta, "resolve_variables", AsyncMock(return_value={}))

    async def on_this_worker(op: Any, _targets: object, local: Callable[[], Awaitable[Any]], **_: Any) -> Any:
        if worker.before_the_remount is not None:
            await worker.before_the_remount()
        assert {row["status"] for row in await local()} == {"ok"}
        return FleetResult(op=op.op, results=[]).model_dump()

    monkeypatch.setattr(fleet, "broadcast", on_this_worker)
    with registry.registrations_fresh():
        yield worker
        # The app is every case's: its tools go with the case.
        for title in list(app._mounted_servers):
            await app._deregister_mcp(title)


async def _code_tool(worker: _Worker, monkeypatch: pytest.MonkeyPatch, code: str = _CODE) -> None:
    monkeypatch.setattr(worker.provider, "session_cls", UvSession)
    given = {
        "name": "words",
        "display_name": "Words",
        "type": "code-python",
        "definition": {"code": code},
        "credential": {"kind": "none"},
    }
    await create_connector(ConnectorCreate.model_validate(given))


def _record_by_command(**definition: Any) -> CustomConnectorRecord:
    return custom_record(owner="deployment", definition=definition, credential={"kind": "none"})


async def _server_by_command(worker: _Worker, _monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record_by_command(command=sys.executable, args=[_LINE_SERVER])
    worker.record = record
    tools = [mcp.types.Tool(name="where", inputSchema={"type": "object"})]
    await worker.keep(record.connector_id, record.connector_id, tools)
    await worker.app._remount_connector(record.connector_id)


_SAME_SERVER: list[dict[str, Any]] = [
    {},
    {"name": "renamed"},
    {"description": "Says where."},
    {"category": "other"},
]


@pytest.mark.parametrize(
    ("make", "edits"),
    [
        (_code_tool, [*_SAME_SERVER, {"definition": {"code": _CODE, "variables": ["REGION"]}}]),
        (_server_by_command, _SAME_SERVER),
    ],
    ids=["code tool", "server by command"],
)
async def test_an_edit_that_lists_nothing_leaves_the_process_serving(
    worker: _Worker,
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[[_Worker, pytest.MonkeyPatch], Awaitable[None]],
    edits: list[dict[str, Any]],
) -> None:
    await make(worker, monkeypatch)
    await worker.call()
    [process] = worker.running()
    for fields in edits:
        await worker.edit(**fields)
        await worker.call()
        assert worker.running() == [process], fields
    [server] = worker.app._mounted_servers.values()
    assert worker.app._mcp_bound_tools[server.title] == {"renamed__where"}


async def test_an_edit_of_the_profile_starts_the_next_process_and_leaves_the_former_to_its_idle_end(
    worker: _Worker, deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.profiles["mine"] = profile_of("mine", owner="deployment")
    await _code_tool(worker, monkeypatch)
    await worker.call()
    [former] = worker.running()
    await worker.edit(sandbox_profile="mine")
    assert worker.running() == [former]
    await worker.call()
    assert len(worker.running()) == 2


async def test_an_edit_of_the_code_ends_the_process_and_the_next_call_runs_the_new_code(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _code_tool(worker, monkeypatch)
    assert "here" in await worker.call()
    await worker.edit(definition={"code": _CODE.replace("'here'", "'there'")})
    await poll_until(lambda: worker.running() == [])
    assert "there" in await worker.call()
    assert len(worker.running()) == 1


async def test_a_save_moves_the_prepared_files_only_where_it_changes_them(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _code_tool(worker, monkeypatch)

    async def started() -> tuple[str, str]:
        """The places of the prepared files and of the code the newest process was started from."""
        await worker.call()
        [session] = worker.provider.sessions.values()
        assert isinstance(session, RecordingSession)
        runner, code = session.started_with[-1][-2:]
        return posixpath.dirname(runner), posixpath.dirname(code)

    prepared, code = await started()
    changed = _CODE.replace("'here'", "'there'")
    await worker.edit(definition={"code": changed})
    same_prepared, new_code = await started()
    assert same_prepared == prepared
    assert new_code != code
    await worker.edit(definition={"code": changed, "packages": ["iniconfig==2.1.0"]})
    new_prepared, same_code = await started()
    assert new_prepared != prepared
    assert same_code == new_code


_IMPORTS_FROM_ITS_DIRECTORY = """
from pathlib import Path
Path("helper.py").write_text("VALUE = 'here'")
import helper
"""
_READS_FROM_ITS_DIRECTORY_WHAT_IT_WROTE_BESIDE_ITSELF = """
from pathlib import Path
Path(__file__).with_name("data.txt").write_text("kept")
TEXT = open("data.txt").read()
"""
_READS_BESIDE_ITSELF_WHAT_IT_WROTE_IN_ITS_DIRECTORY = """
from pathlib import Path
Path("data.txt").write_text("kept")
TEXT = Path(__file__).with_name("data.txt").read_text()
"""
_READS_ITSELF_FROM_ITS_DIRECTORY = """
SOURCE = open("tool.py").read()
"""
_READS_THE_LOCK_FROM_ITS_DIRECTORY = """
SOURCE = open("tai42_code_tool.py.lock").read()
"""
_NO_FILE = r"FileNotFoundError: \[Errno 2\] No such file or directory: "


@pytest.mark.parametrize(
    ("top_level", "failure"),
    [
        (_IMPORTS_FROM_ITS_DIRECTORY, r"ModuleNotFoundError: No module named 'helper' \(tool\.py line 4\)"),
        (_READS_FROM_ITS_DIRECTORY_WHAT_IT_WROTE_BESIDE_ITSELF, rf"{_NO_FILE}'data\.txt' \(tool\.py line 4\)"),
        (
            _READS_BESIDE_ITSELF_WHAT_IT_WROTE_IN_ITS_DIRECTORY,
            rf"{_NO_FILE}'/\S+\.files-[0-9a-f]{{64}}/data\.txt' \(tool\.py line 4\)",
        ),
        (_READS_ITSELF_FROM_ITS_DIRECTORY, rf"{_NO_FILE}'tool\.py' \(tool\.py line 2\)"),
        (_READS_THE_LOCK_FROM_ITS_DIRECTORY, rf"{_NO_FILE}'tai42_code_tool\.py\.lock' \(tool\.py line 2\)"),
    ],
    ids=["import", "read of a file beside itself", "read of a file in its directory", "its own file", "the lock"],
)
async def test_the_save_refuses_code_no_start_can_run(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch, top_level: str, failure: str
) -> None:
    with pytest.raises(BadRequestError) as refused:
        await _code_tool(worker, monkeypatch, top_level + _CODE)
    assert re.fullmatch(f"Words did not start: {failure}", refused.value.message)
    assert worker.record is None


_VIEW = """
import json
import os
import sys

_DIRECTORY = os.getcwd()
_SEEN = json.dumps(
    {
        "directory": _DIRECTORY,
        "directory holds": os.listdir(),
        "module": __file__,
        "beside the module": os.listdir(os.path.dirname(__file__)),
        "runner": sys.modules["tai42_code_tool"].__file__,
        "arguments": sys.argv,
        "path": sys.path[:2],
        "PYTHONPATH": os.environ["PYTHONPATH"].split(":"),
    }
).replace(os.path.dirname(_DIRECTORY), "")


def where() -> str:
    return _SEEN


where.__doc__ = _SEEN
"""


async def test_the_save_and_every_start_show_the_code_one_layout(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _code_tool(worker, monkeypatch, _VIEW)
    assert worker.record is not None
    tool_id = worker.record.connector_id

    async def started() -> dict[str, Any]:
        """What the code sees in the process that answers now."""
        return json.loads(ast.literal_eval(await worker.call())["result"])

    async def one_layout() -> str:
        """Have the save and two starts of its code see the same; the module's path."""
        assert worker.kept is not None
        listed = json.loads(worker.kept.tools[0].description or "")
        first = await started()
        [server] = worker.app._mounted_servers.values()
        await end_server_processes(server.title)
        assert await started() == first
        assert re.fullmatch(rf"/{tool_id}\.[0-9a-f]{{32}}", listed.pop("directory"))
        assert first.pop("directory") == f"/{tool_id}"
        assert listed == first
        # The stand-in session keeps the process's environment there.
        assert first["directory holds"] == ["env"]
        module, runner = first["module"], first["runner"]
        assert re.fullmatch(rf"/{tool_id}\.files-[0-9a-f]{{64}}/tool\.py", module)
        assert re.fullmatch(rf"/{tool_id}\.prepared-[0-9a-f]{{64}}/tai42_code_tool\.py", runner)
        assert first["beside the module"] == ["tool.py"]
        assert first["arguments"] == [runner, module]
        assert first["path"] == first["PYTHONPATH"] == [posixpath.dirname(module), posixpath.dirname(runner)]
        return module

    saved = await one_layout()
    await worker.edit(definition={"code": f"{_VIEW}\n# edited\n"})
    assert await one_layout() != saved


async def test_a_code_tool_that_empties_its_directory_starts_again(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _code_tool(worker, monkeypatch)
    sweeping = """
from pathlib import Path


def where() -> str:
    for path in Path().rglob("*"):
        if path.is_file():
            path.unlink()
    return "swept"
"""
    await worker.edit(definition={"code": sweeping})
    [session] = worker.provider.sessions.values()
    assert isinstance(session, UvSession)

    async def swept() -> None:
        """Have the server sweep its directory, and end its process."""
        assert "swept" in await worker.call()
        session.take_back()
        [server] = worker.app._mounted_servers.values()
        await end_server_processes(server.title)

    await swept()
    await swept()
    await worker.edit(definition={"code": _CODE})
    assert "here" in await worker.call()


async def test_a_start_under_way_when_an_edit_of_the_code_is_taken_up_leaves_the_new_code_serving(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _code_tool(worker, monkeypatch)
    await worker.call()
    under_way: list[asyncio.Task[str]] = []

    async def call_and_start() -> None:
        [former] = worker.running()
        under_way.append(asyncio.create_task(worker.call()))
        await poll_until(lambda: worker.running() != [former])

    worker.before_the_remount = call_and_start
    await worker.edit(definition={"code": _CODE.replace("'here'", "'there'")})
    await under_way[0]
    assert "there" in await worker.call()
    await poll_until(lambda: len(worker.running()) == 1)
    [serving] = worker.running()
    assert "there" in await worker.call()
    assert worker.running() == [serving]


async def test_a_record_replaced_under_its_kept_listing_is_served_by_its_own_launch_from_the_next_call(
    worker: _Worker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _server_by_command(worker, monkeypatch)
    await worker.call()
    [former] = worker.running()
    worker.record = _record_by_command(
        command="env", args=[sys.executable, _LINE_SERVER, "restored"], env={"GIVEN": "restored"}
    )
    await worker.app._remount_connector(worker.record.connector_id)
    assert "restored" in await worker.call()
    assert worker.running() == [former, former + 1]
