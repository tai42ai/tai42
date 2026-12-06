"""The stdio serve: who a ``tools/call`` it handles runs as.

The real app is served through :func:`serve_stdio` and FastMCP's stdio transport; only the process's
pipes are replaced by in-memory streams an MCP client session drives. Each outermost run's row is
captured at the runs-index chokepoint with the door's deposited context. With access control on the
access-control store and its Redis are fakes, and the serve's boot seeds the deployment's own principal.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import fastmcp.server.mixins.transport as fastmcp_transport
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CallToolResult, TextContent
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.cli.mcp_app as mcp_app
import tai42_skeleton.versioning as versioning_module
from tai42_skeleton.access_control import backup as ac_backup
from tai42_skeleton.access_control import policy_version, principal_lifecycle, roles
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DEPLOYMENT_KIND, DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.runs.chokepoint import RunRecord
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools import dispatch_scope as dispatch_scope_module

from .._fakes.memory_versioned_store import MemoryVersionedStore
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

_TOOL = "shout"


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "tools": [{"title": "fxt", "module": "tests.app._fixtures.extended_tools", "include": [_TOOL]}],
            "default_routers": "none",
        }
    )


@pytest.fixture
def access_control_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as patched:
        patched.setenv("ACCESS_CONTROL_ENABLE", "false")
        reset_all_settings()
        yield
    reset_all_settings()


@pytest.fixture
def access_control_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAccessControlPg]:
    """Access control on over a faked access-control store, its roles seeded as a fresh deployment's are."""
    roles_store = MemoryVersionedStore()
    with monkeypatch.context() as patched:
        patched.setenv("ACCESS_CONTROL_ENABLE", "true")
        reset_all_settings()
        pg = FakeAccessControlPg()
        install_access_control_stores(patched, pg, FakeRedis())
        patched.setattr(versioning_module, "versioned_store", lambda: roles_store)
        yield pg
    reset_all_settings()


async def _seed_the_deployment_s_own() -> None:
    await roles.seed_default_roles()
    await principal_lifecycle.seed_deployment_principal(roles.EDITOR_ROLE)


@pytest.fixture
def recorded_runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each outermost run's row fields, with the ``actor`` of the door context deposited for it."""
    rows: list[dict[str, Any]] = []

    @asynccontextmanager
    async def _record(**fields: Any) -> AsyncIterator[RunRecord]:
        deposited = current_state_context()
        rows.append({**fields, "actor": deposited.actor if deposited is not None else None})
        yield RunRecord()

    monkeypatch.setattr(dispatch_scope_module, "record_outermost_run", _record)
    return rows


@asynccontextmanager
async def _stdio_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ClientSession]:
    """Serve the app over stdio and yield an initialized client on its pipes; the pipes close on exit."""
    async with create_client_server_memory_streams() as (client_streams, server_streams):

        @asynccontextmanager
        async def _pipes() -> AsyncIterator[Any]:
            yield server_streams

        monkeypatch.setattr(fastmcp_transport, "stdio_server", _pipes)
        async with anyio.create_task_group() as serving:
            serving.start_soon(mcp_app.serve_stdio, app, _manifest())
            async with ClientSession(*client_streams) as client:
                await client.initialize()
                yield client
            await client_streams[1].aclose()


async def _call_over_stdio(monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Serve the app over stdio, call ``name`` from a client on its pipes, then close the pipes."""
    async with _stdio_client(monkeypatch) as client:
        return await client.call_tool(name, arguments)


async def _set_the_deployment_s_own_disabled(disabled: bool) -> None:
    async with access_control_store().principal_guard_txn() as guard:
        await guard.set_disabled("deployment", disabled)
    await policy_version.bump_policy_version()


@pytest.mark.usefixtures("access_control_off")
async def test_with_access_control_off_a_stdio_call_runs_as_the_deployment(
    monkeypatch: pytest.MonkeyPatch, recorded_runs: list[dict[str, Any]]
) -> None:
    result = await _call_over_stdio(monkeypatch, _TOOL, {"text": "hi"})

    assert not result.isError
    [row] = recorded_runs
    assert (row["door"], row["principal"], row["key"], row["actor"]) == ("mcp", "deployment", None, "deployment")


async def test_with_access_control_on_a_fresh_deployment_s_stdio_call_runs_as_its_own_principal(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    result = await _call_over_stdio(monkeypatch, _TOOL, {"text": "hi"})

    assert not result.isError, result.content
    [row] = recorded_runs
    assert (row["door"], row["principal"], row["key"], row["actor"]) == ("mcp", "deployment", None, "deployment")


async def test_with_access_control_on_a_deployment_whose_principals_were_created_with_it_off_serves_as_its_own(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    # The roles stand from an earlier boot with access control on; a principal is created with it off.
    await roles.seed_default_roles()
    with monkeypatch.context() as gate:
        gate.setenv("ACCESS_CONTROL_ENABLE", "false")
        reset_all_settings()
        await principals_ops.create_principal("alice", "human", "alice", roles.RESERVED_ADMIN_ROLE)
    reset_all_settings()

    result = await _call_over_stdio(monkeypatch, _TOOL, {"text": "hi"})

    assert not result.isError, result.content
    [row] = recorded_runs
    assert (row["door"], row["principal"], row["key"], row["actor"]) == ("mcp", "deployment", None, "deployment")


async def test_with_access_control_on_a_deployment_s_own_principal_with_no_policy_refuses_the_serve(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    access_control_on.add_principal(DEPLOYMENT_PRINCIPAL, kind=DEPLOYMENT_KIND, display_name=DEPLOYMENT_PRINCIPAL)

    with pytest.raises(IdentityBindError) as refused:
        await mcp_app.serve_stdio(app, _manifest())

    assert str(refused.value) == "the mcp door's identity cannot be bound: its principal has no policy"
    assert recorded_runs == []


async def test_with_access_control_on_a_deployment_restored_with_it_off_serves_as_its_own_principal(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    # A set-up deployment's archive restored into a fresh one with access control off, then served with it on.
    await _seed_the_deployment_s_own()
    archive = await ac_backup.export_access_control()
    with monkeypatch.context() as fresh:
        install_access_control_stores(fresh, FakeAccessControlPg(), FakeRedis())
        fresh.setenv("ACCESS_CONTROL_ENABLE", "false")
        reset_all_settings()
        report = await ac_backup.import_access_control(archive, "skip")
        fresh.setenv("ACCESS_CONTROL_ENABLE", "true")
        reset_all_settings()

        result = await _call_over_stdio(fresh, _TOOL, {"text": "hi"})
    reset_all_settings()

    assert report.errors == []
    assert not result.isError, result.content
    [row] = recorded_runs
    assert (row["door"], row["principal"], row["key"], row["actor"]) == ("mcp", "deployment", None, "deployment")


async def test_with_access_control_on_a_disabled_deployment_s_own_principal_refuses_the_serve(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    await _seed_the_deployment_s_own()
    await _set_the_deployment_s_own_disabled(True)

    with pytest.raises(IdentityBindError) as refused:
        await mcp_app.serve_stdio(app, _manifest())

    assert str(refused.value) == "the mcp door's identity cannot be bound: its principal is disabled"
    assert recorded_runs == []


async def test_with_access_control_on_a_disable_mid_serve_refuses_the_next_stdio_call(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    await _seed_the_deployment_s_own()

    async with _stdio_client(monkeypatch) as client:
        served = await client.call_tool(_TOOL, {"text": "hi"})
        await _set_the_deployment_s_own_disabled(True)
        refused = await client.call_tool(_TOOL, {"text": "hi"})

    assert not served.isError, served.content
    assert refused.isError
    [text] = refused.content
    assert isinstance(text, TextContent)
    assert text.text == "access denied: principal 'deployment' is disabled"


async def test_with_access_control_on_a_re_enable_mid_serve_serves_the_next_stdio_call(
    monkeypatch: pytest.MonkeyPatch, access_control_on: FakeAccessControlPg, recorded_runs: list[dict[str, Any]]
) -> None:
    await _seed_the_deployment_s_own()

    async with _stdio_client(monkeypatch) as client:
        await _set_the_deployment_s_own_disabled(True)
        refused = await client.call_tool(_TOOL, {"text": "hi"})
        await _set_the_deployment_s_own_disabled(False)
        served = await client.call_tool(_TOOL, {"text": "hi"})

    assert refused.isError
    assert not served.isError, served.content
    row = recorded_runs[-1]
    assert (row["door"], row["principal"], row["key"], row["actor"]) == ("mcp", "deployment", None, "deployment")
