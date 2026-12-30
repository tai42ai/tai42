"""A code tool's create over the shipped runner: ``uv`` locks and runs it, and its tools are listed before the write.

``uv`` resolves against the package index, in the cache of whoever runs the test.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import mcp.types
import pytest
from tai42_contract.connectors.types import CustomConnectorRecord

from tai42_skeleton.connectors.command_server.asking import CommandServer, OwnerAsking
from tai42_skeleton.connectors.command_server.doors import call_command_server
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key
from tai42_skeleton.connectors.custom import create, save
from tai42_skeleton.connectors.custom.create import ConnectorCreate, create_connector
from tai42_skeleton.connectors.custom.descriptor import SUB_SERVICE_ID
from tai42_skeleton.connectors.custom.validation import validated_declaration
from tai42_skeleton.connectors.runtime.launch import resolve_mcp_server
from tai42_skeleton.operations.errors import BadRequestError

from ..._fakes.ownership_check import set_ownership_gate
from ._servers import WRITTEN
from ._uv_session import UvSession
from .conftest import CommandSandbox, Deployment, RecordingSession

_CODE = '''
def count(text: str) -> int:
    """Count the words of a text."""
    return len(text.split())


def _helper() -> None: ...
'''


class _Written:
    """What the create's transaction wrote, and what stood in the sandbox as it opened."""

    def __init__(self, provider: CommandSandbox) -> None:
        self.runtime = lambda: provider.runtime_of(command_workspace_key("deployment", "default"))
        self.records: list[CustomConnectorRecord] = []
        self.listings: list[Sequence[mcp.types.Tool]] = []
        self.opened = 0
        self.processes_run_by_then = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        self.opened += 1
        self.processes_run_by_then = len(self.runtime().processes)
        yield SimpleNamespace(conn=None)

    async def record(self, _conn: object, record: CustomConnectorRecord) -> CustomConnectorRecord:
        self.records.append(record)
        return record

    async def listing(self, _title: str, _connector_id: str, tools: Sequence[mcp.types.Tool], *, conn: object) -> None:
        self.listings.append(tools)


@pytest.fixture
def written(deployment: Deployment, provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch) -> _Written:
    """The deployment's own principal creates over a store that only notes its writes."""
    written = _Written(provider)
    monkeypatch.setattr(provider, "session_cls", UvSession)
    set_ownership_gate(monkeypatch, enable=False)
    monkeypatch.setattr(create, "require_connector_store", lambda: None)
    monkeypatch.setattr(save, "refuse_taken_name", AsyncMock())
    monkeypatch.setattr(create, "record_transaction", written.transaction)
    monkeypatch.setattr(create, "create_custom_connector", written.record)
    monkeypatch.setattr(create, "keep_listing", written.listing)
    monkeypatch.setattr(create, "remount_on_every_worker", AsyncMock())
    return written


def _given(code: str) -> ConnectorCreate:
    return ConnectorCreate.model_validate(
        {
            "name": "words",
            "display_name": "Words",
            "type": "code-python",
            "definition": {"code": code, "packages": ["iniconfig==2.1.0"]},
            "credential": {"kind": "none"},
        }
    )


def _left(runtime: RecordingSession) -> list[tuple[str, str]]:
    """The files of the type's directory: the kind of the place each lies in, and its name."""
    left = []
    for path in runtime.files:
        if "/code-python/" in path:
            place, name = posixpath.split(path)
            [kind] = re.findall(r"/code-python/[^/.]+\.(files|prepared)-[0-9a-f]{64}$", place)
            left.append((kind, name))
    return sorted(left)


_PLACED = [
    ("files", "tool.py"),
    ("prepared", "tai42_code_tool.py"),
    ("prepared", "tai42_code_tool.py.lock"),
]


async def test_a_create_lists_the_tools_before_it_writes_and_the_kept_files_serve_them(written: _Written) -> None:
    created = await create_connector(_given(_CODE))
    assert (written.opened, written.processes_run_by_then, written.records) == (1, 1, [created])
    assert [[tool.name for tool in tools] for tools in written.listings] == [["count"]]
    assert created.prepared.keys() == {"tai42_code_tool.py", "tai42_code_tool.py.lock"}
    assert 'name = "iniconfig"\nversion = "2.1.0"' in created.prepared["tai42_code_tool.py.lock"]
    runtime = written.runtime()
    assert not runtime.processes[0].running
    assert _left(runtime) == _PLACED

    server = CommandServer(
        title=created.connector_id,
        connector_id=created.connector_id,
        type_id=created.type,
        display_name=created.display_name,
        owner=created.owner,
        launch=resolve_mcp_server(validated_declaration(created), SUB_SERVICE_ID),
        profile=created.sandbox_profile,
        call_timeout_seconds=300.0,
        probe_timeout_seconds=15.0,
    )
    asking = OwnerAsking(server=server, listed_at=WRITTEN, prepared=created.prepared)
    result = await call_command_server(asking, "count", {"text": "one two three"})
    assert result.structuredContent == {"result": 3}
    assert runtime.ran.count(["uv", "lock", "--script", "tai42_code_tool.py"]) == 1


async def test_a_create_whose_code_does_not_load_writes_nothing_and_leaves_its_places(written: _Written) -> None:
    with pytest.raises(BadRequestError) as caught:
        await create_connector(_given("import no_such_module\n\ndef count() -> int:\n    return 1\n"))
    refusal = "Words did not start: ModuleNotFoundError: No module named 'no_such_module' (tool.py line 1)"
    assert caught.value.message == refusal
    assert written.opened == 0
    runtime = written.runtime()
    assert not runtime.processes[0].running
    assert _left(runtime) == _PLACED
