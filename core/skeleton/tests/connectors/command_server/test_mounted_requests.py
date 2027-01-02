"""A mounted command server through the dispatch, the listing and the eviction, its processes real."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock

import fastmcp
import mcp.types
import pytest
from pydantic import BaseModel, ConfigDict
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ConnectorRef, ResolvedConnection
from tai42_contract.connectors.providers import ConfigFieldSpec
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.retry import RetryLevel
from tai42_contract.tools import ClientToolError
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.connectors import command_requests, managed_listing
from tai42_skeleton.connectors import token_injection as ti
from tai42_skeleton.connectors.command_entry import CommandServerEntry, entry_transport
from tai42_skeleton.connectors.command_requests import CommandServerRecord, register_command_server_records
from tai42_skeleton.connectors.command_server import call_meta, doors
from tai42_skeleton.connectors.command_server.asking import OwnerAsking
from tai42_skeleton.connectors.command_server.refusals import CommandServerRefusedError
from tai42_skeleton.connectors.command_server.server_process import start_lifetime
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.managed_listing import (
    ActListingFailedError,
    ManagedEntryNeedsConnectionError,
    MountedServer,
    list_entry,
    list_with_connection,
)
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.refresh import ConnectorErroredError
from tai42_skeleton.connectors.settings import connector_adapter_settings
from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.connectors.structured_errors import CONNECTOR_ERROR_PREFIX, extract_connector_error_payload
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.routers import tools as tools_router
from tai42_skeleton.tools import mcp_health, mcp_start
from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_call_wrapper
from tai42_skeleton.tools.binding.surface import remove_surface_tool
from tai42_skeleton.tools.mcp_start import McpStartPending
from tai42_skeleton.tools.retry import dispatch_with_retry

from ..._fakes.resolved_connection import resolved_connection
from ..._http_requests import http_request
from ..._http_responses import response_error
from ..conftest import CID, form_descriptor, form_way, installed
from ..custom._records import custom_record
from ._servers import command_server
from .conftest import CommandSandbox, Deployment, profile_of

LISTED = datetime(2026, 2, 1, tzinfo=UTC)


class _Input(BaseModel):
    model_config = ConfigDict(extra="allow")


_INPUT_SCHEMA = ArgumentSchema(_Input.model_json_schema())


def _record(**fields: Any) -> CommandServerRecord:
    """The record of carol's connector Acme, ``fields`` over it."""
    given = {"type_id": "mcp-command", "display_name": "Acme", "owner": "carol", "launch": command_server().launch}
    return CommandServerRecord(**{**given, **fields})


class _Mounted:
    """The mounted server ``acme``, its connector's record, its connection and its kept listing."""

    def __init__(self) -> None:
        self.record = _record()
        self.connection = resolved_connection(CID, "acme", fields={"given": "alice's"}, enabled_sub_services=["mail"])
        self.kept: KeptListing | None = None
        self.read: list[str] = []
        self.own: dict[str, float] = {}

    @property
    def config(self) -> CommandServerEntry:
        config = MountedServer(
            title="acme",
            connector=custom_connector_entry(custom_record(connector_id="acme", name="acme")),
            prefix="acme",
            ref=ConnectorRef(connector_id="acme", sub_service="mail"),
            launch=command_server().launch,
            settings=MountedServerSettings.model_validate({"connector_id": "acme", "sub_service": "mail", **self.own}),
            kept_tools=None,
        ).config
        assert isinstance(config, CommandServerEntry)
        return config

    async def call(self, **arguments: Any) -> dict[str, Any]:
        return await mcp_tool_call_wrapper(self.config, "where", _Input, arguments, advertised_schema=_INPUT_SCHEMA)

    async def list_in_an_act(self) -> KeptListing:
        async def stands() -> None:
            return None

        return await list_with_connection(
            self.config, self.connection, _no_client, _no_client, prefix="acme", outdated=stands
        )


def _no_client(*_: Any) -> Any:
    raise AssertionError("a command server is reached over no MCP client")


@pytest.fixture
def mounted(monkeypatch: pytest.MonkeyPatch, deployment: object) -> Iterator[_Mounted]:
    standing = _Mounted()

    async def record_of(connector_id: str) -> CommandServerRecord:
        standing.read.append(connector_id)
        return standing.record

    async def resolve(*_: Any) -> ResolvedConnection:
        return standing.connection

    async def read_kept(_title: str) -> KeptListing | None:
        return standing.kept

    async def keep(title: str, connector_id: str, tools: list[mcp.types.Tool]) -> KeptListing:
        standing.kept = KeptListing(title, connector_id, tools, LISTED)
        return standing.kept

    monkeypatch.setattr(command_requests, "_read_record", None)
    register_command_server_records(record_of)
    monkeypatch.setattr(ti, "resolve_connection", resolve)
    monkeypatch.setattr(ti, "note_connection_used", lambda _resolved: None)
    monkeypatch.setattr(managed_listing, "listing_store_configured", lambda: True)
    monkeypatch.setattr(managed_listing, "keep_listing", keep)
    for module in (managed_listing, command_requests):
        monkeypatch.setattr(module, "read_kept_listing", read_kept)
    monkeypatch.setattr(mcp_health, "_HEALTH", {})
    descriptor = form_descriptor("acme", "mail")
    descriptor.ways = [form_way([ConfigFieldSpec(key="given", label="Given", target="env", name="GIVEN")])]
    descriptor.sub_services["mail"].mcp_server = command_server().launch
    with registry.registrations_fresh():
        registry.register_connector(installed(descriptor))
        yield standing


def test_a_sandbox_launch_is_an_entry_of_its_own_kind(mounted: _Mounted) -> None:
    assert entry_transport(mounted.config) == "sandbox"
    assert mounted.config == mounted.config


async def test_a_call_runs_with_its_connection_and_the_record_as_it_stands(
    mounted: _Mounted, provider: CommandSandbox
) -> None:
    ran = await mounted.call(a=1)
    assert (ran["env"]["GIVEN"], ran["arguments"]) == ("alice's", {"a": 1})
    mounted.record = _record(session="owner")
    assert (await mounted.call())["env"]["GIVEN"] == "launch"
    assert mounted.read == ["acme", "acme"]
    assert provider.created_keys == [
        command_workspace_key("alice", "default"),
        command_workspace_key("carol", "default"),
    ]
    assert mcp_health.snapshot("acme")["last_success"] is not None


async def test_a_call_starts_the_launch_of_the_record_whatever_the_mounted_entry_was_made_from(
    mounted: _Mounted,
) -> None:
    config = mounted.config
    mounted.record = _record(launch=command_server().launch.model_copy(update={"env": {"LAUNCHED": "since"}}))
    ran = await mcp_tool_call_wrapper(config, "where", _Input, {}, advertised_schema=_INPUT_SCHEMA)
    assert ran["env"]["LAUNCHED"] == "since"


@pytest.mark.parametrize("listed", [True, False])
async def test_an_owner_s_server_is_asked_with_what_its_record_names(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    asked: list[Any] = []

    async def call(asking: Any, *_: Any) -> mcp.types.CallToolResult:
        asked.append(asking)
        return mcp.types.CallToolResult(content=[])

    monkeypatch.setattr(doors, "call_command_server", call)
    mounted.kept = KeptListing("acme", "acme", [], LISTED) if listed else None
    mounted.record = _record(
        type_id="t",
        session="owner",
        profile="small",
        prepared={"A": "b"},
        connectors=["other"],
        variables=["TOKEN"],
        runs_as="k-carol",
        runs_as_fingerprint="fp-carol",
    )
    await mounted.call()
    [asking] = asked
    assert isinstance(asking, OwnerAsking)
    assert asking.listed_at == (LISTED if listed else datetime.min.replace(tzinfo=UTC))
    assert (asking.prepared, asking.connectors, asking.variables) == ({"A": "b"}, ["other"], ["TOKEN"])
    assert (asking.runs_as, asking.runs_as_fingerprint) == ("k-carol", "fp-carol")
    assert (asking.server.owner, asking.server.profile, asking.server.type_id) == ("carol", "small", "t")


@pytest.mark.parametrize("session", ["connection", "owner"])
@pytest.mark.parametrize(
    ("own", "waits"),
    [({}, (40.0, 7.0)), ({"call_timeout_seconds": 600.0, "probe_timeout_seconds": 60.0}, (600.0, 60.0))],
)
async def test_a_server_is_asked_with_its_own_timeouts_or_the_installations(
    mounted: _Mounted,
    monkeypatch: pytest.MonkeyPatch,
    session: str,
    own: dict[str, float],
    waits: tuple[float, float],
) -> None:
    monkeypatch.setenv("TAI_MCP_CALL_TIMEOUT_SECONDS", "40")
    monkeypatch.setenv("TAI_MCP_MCP_PROBE_TIMEOUT", "7")
    reset_all_settings()
    call = AsyncMock(return_value=mcp.types.CallToolResult(content=[]))
    monkeypatch.setattr(doors, "call_command_server", call)
    mounted.record = _record(session=session)
    mounted.own = own
    await mounted.call()
    assert call.await_args is not None
    server = call.await_args.args[0].server
    assert (server.call_timeout_seconds, server.probe_timeout_seconds) == waits


async def test_a_refused_start_tells_the_caller_why_and_says_nothing_of_health(mounted: _Mounted) -> None:
    mounted.record = _record(profile="off")
    with pytest.raises(CommandServerRefusedError, match=r"^sandbox profile off is disabled$") as refused:
        await mounted.call()
    assert error_kind(refused.value) is ErrorKind.CONFLICT
    assert mcp_health.snapshot("acme")["last_error"] is None


@pytest.fixture
async def bound_tool(
    process_app_with_empty_manifest: TaiMCP,
    mounted: _Mounted,
    deployment: Deployment,
    monkeypatch: pytest.MonkeyPatch,
    door_context: object,
    as_the_platform: None,
) -> AsyncIterator[TaiMCP]:
    """The app, serving on the test's loop, with the mounted server's tool ``acme__where`` bound.

    The server's owner has no connection of their own, and no variable has a value.
    """

    async def no_value(*_: Any, **__: Any) -> dict[str, str]:
        raise ConflictError("Acme cannot read TOKEN: has no value")

    async def no_connection(*_: Any) -> ResolvedConnection:
        raise ConnectionRefusedByResolverError("no connection")

    monkeypatch.setattr(call_meta, "resolve_variables", no_value)
    monkeypatch.setattr(call_meta, "resolve_own_connection", no_connection)
    deployment.profiles["theirs"] = profile_of("theirs", owner="dave")
    app = process_app_with_empty_manifest
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(app, "serving_loop", lambda: loop)
    monkeypatch.setattr(instance, "_app", app)
    manifest = app._tool_binding._require_manifest()
    manifest.include_title_mcp_tools_map["acme"] = manifest.exclude_title_mcp_tools_map["acme"] = frozenset()
    app._tool_binding.mcp_tools(mounted.config, [mcp.types.Tool(name="where", inputSchema={"type": "object"})])
    yield app
    remove_surface_tool(app._fast_mcp, "acme__where")


async def _told_by_the_run_tool_door() -> tuple[int, str]:
    """The status and the error the run-tool door answers a call of ``acme__where`` with."""
    body = json.dumps({"tool_name": "acme__where", "arguments": {}}).encode()
    answer = await tools_router.run_tool(http_request("POST", "/api/run-tool", body=body, after_body="disconnect"))
    return answer.status_code, response_error(answer)


async def _told_to_a_client_and_a_model(app: TaiMCP) -> tuple[str, str]:
    """What an MCP client and an agent's tool call read of a failed call of ``acme__where``."""
    async with fastmcp.Client(app._fast_mcp) as client:
        wired = await client.call_tool("acme__where", {}, raise_on_error=False)
    assert wired.is_error
    [told] = wired.content
    assert isinstance(told, mcp.types.TextContent)
    [handle] = await app.tools.get_client_tools(["acme__where"])
    with pytest.raises(ClientToolError) as handed:
        await handle.invoke({})
    return told.text, str(handed.value)


_PROFILE_OFF = ({"profile": "off"}, "sandbox profile off is disabled")
_PROFILE_OUT_OF_REACH = ({"profile": "theirs"}, "sandbox profile theirs is not yours or does not exist")
_PROFILE_DELETED = ({"profile": "old"}, "sandbox profile old does not exist (deleted)")
_REFUSED_BY_THE_SANDBOX = ({"profile": "small"}, "this provider does not enforce the resource caps cpu, memory_mb")
_NO_CONNECTION = (
    {"session": "owner", "connectors": ["removed"]},
    "Acme cannot use removed: does not exist (deleted)",
)
_NO_VALUE = ({"session": "owner", "variables": ["TOKEN"]}, "Acme cannot read TOKEN: has no value")


@pytest.mark.parametrize(
    ("record", "text", "status"),
    [
        (*_PROFILE_OFF, 409),
        (*_PROFILE_OUT_OF_REACH, 404),
        (*_NO_CONNECTION, 409),
        (*_NO_VALUE, 409),
        (*_PROFILE_DELETED, 404),
        (*_REFUSED_BY_THE_SANDBOX, 400),
    ],
)
async def test_the_run_tool_door_answers_a_refused_call_with_the_refusal_s_status(
    bound_tool: TaiMCP, mounted: _Mounted, record: dict[str, Any], text: str, status: int
) -> None:
    mounted.record = _record(**record)
    assert await _told_by_the_run_tool_door() == (status, text)


@pytest.mark.parametrize(
    ("record", "text"),
    [_PROFILE_OFF, _PROFILE_OUT_OF_REACH, _NO_CONNECTION, _NO_VALUE, _PROFILE_DELETED, _REFUSED_BY_THE_SANDBOX],
)
async def test_a_client_and_a_model_read_a_refused_call_s_words_where_error_details_are_masked(
    bound_tool: TaiMCP, mounted: _Mounted, monkeypatch: pytest.MonkeyPatch, record: dict[str, Any], text: str
) -> None:
    monkeypatch.setattr(fastmcp.settings, "mask_error_details", True)
    mounted.record = _record(**record)
    assert await _told_to_a_client_and_a_model(bound_tool) == (text, text)


@pytest.fixture
async def held_start(provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Event]:
    """A start that ends once the event is set, and a call that waits 0.05 seconds for one."""
    may_end = asyncio.Event()
    create_compute = provider._create_compute

    async def held(*args: Any) -> Any:
        await park_until(may_end)
        return await create_compute(*args)

    monkeypatch.setattr(provider, "_create_compute", held)
    monkeypatch.setenv("TAI_MCP_CALL_TIMEOUT_SECONDS", "0.05")
    reset_all_settings()
    yield may_end
    await mcp_start.aclose()


async def test_every_door_tells_a_start_that_outlasts_the_wait_where_error_details_are_masked(
    bound_tool: TaiMCP, held_start: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fastmcp.settings, "mask_error_details", True)
    text = (
        "MCP server 'acme' start still in progress after 0.05s; "
        f"it continues up to the start budget {start_lifetime(command_server())}s"
    )
    assert await _told_to_a_client_and_a_model(bound_tool) == (text, text)
    assert await _told_by_the_run_tool_door() == (500, text)


async def test_a_start_that_outlasts_the_wait_is_told_and_joined_by_the_next_call(
    mounted: _Mounted, provider: CommandSandbox, held_start: asyncio.Event
) -> None:
    with pytest.raises(McpStartPending, match=r"MCP server 'acme' start still in progress after 0\.05s"):
        await mounted.call()
    assert mcp_health.snapshot("acme")["last_error"] is None
    mounted.own = {"call_timeout_seconds": 60.0}
    held_start.set()
    assert (await mounted.call())["env"]["GIVEN"] == "alice's"
    assert len(provider.created_keys) == 1


async def test_a_call_that_finds_its_process_gone_is_answered_as_unreachable_and_the_next_starts_another(
    mounted: _Mounted, provider: CommandSandbox
) -> None:
    first = (await mounted.call())["pid"]
    await provider.sleep_session((await provider.list_sessions())[0].id)
    gone = extract_connector_error_payload(cast("mcp.types.CallToolResult", await mounted.call()))
    assert gone is not None
    assert gone["code"] == "upstream_mcp_unavailable"
    assert (await mounted.call())["pid"] != first


async def test_a_server_that_never_starts_is_answered_as_unreachable(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch, provider: CommandSandbox
) -> None:
    starts: list[object] = []

    async def failing(*args: Any) -> Any:
        starts.append(args)
        raise OSError("the engine is down")

    monkeypatch.setattr(provider, "_create_compute", failing)
    answer = await mounted.call()
    assert "upstream" in json.dumps(answer, default=str)
    assert len(starts) == 1
    assert mcp_health.snapshot("acme")["consecutive_failures"] == 1


async def test_a_failure_of_the_request_is_a_structured_result_and_a_health_failure(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def call(*_: Any) -> Any:
        raise RuntimeError("no such answer")

    monkeypatch.setattr(doors, "call_command_server", call)
    answer = await mounted.call()
    assert "no such answer" not in json.dumps(answer, default=str)
    last_error = mcp_health.snapshot("acme")["last_error"]
    assert last_error is not None
    assert last_error["message"] == "no such answer"


def _answering_its_token_expired(mounted: _Mounted, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Have the server's tool answer that its access token expired; each token it was called with."""
    mounted.connection = resolved_connection(CID, "acme", token="stale", enabled_sub_services=["mail"])
    sent: list[str] = []

    async def call(asking: Any, *_: Any) -> mcp.types.CallToolResult:
        sent.append(asking.access_token.get_secret_value())
        text = f'{CONNECTOR_ERROR_PREFIX}{{"code": "token_expired"}}'
        return mcp.types.CallToolResult(content=[mcp.types.TextContent(type="text", text=text)], isError=True)

    monkeypatch.setattr(doors, "call_command_server", call)
    return sent


async def test_a_tool_that_answers_its_token_expired_is_not_called_again_and_the_sign_in_is_renewed(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _answering_its_token_expired(mounted, monkeypatch)
    refreshed: list[str] = []

    async def refresh(_config: Any, _served: Any, failed: str) -> None:
        refreshed.append(failed)

    monkeypatch.setattr(ti, "_force_refresh", refresh)
    payload = extract_connector_error_payload(cast("mcp.types.CallToolResult", await mounted.call()))
    assert payload is not None
    assert payload["code"] == "auth_expired"
    assert payload["message"].startswith("the tool answered that the sign-in had expired")
    assert (sent, refreshed) == (["stale"], ["stale"])


async def test_a_tool_that_answers_its_token_expired_is_called_once_where_the_sign_in_cannot_be_renewed(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _answering_its_token_expired(mounted, monkeypatch)

    async def refresh(*_: Any) -> None:
        raise ConnectorErroredError("the grant was refused", connection_id=CID)

    monkeypatch.setattr(ti, "_force_refresh", refresh)
    answer = await dispatch_with_retry("acme__where", RetryLevel.RETURNED_FAILURE, mounted.call)
    payload = extract_connector_error_payload(answer)
    assert payload is not None
    assert (payload["code"], sent) == ("reconnect_required", ["stale"])


async def test_an_access_token_reaches_the_process_with_the_call(mounted: _Mounted) -> None:
    mounted.connection = resolved_connection(CID, "acme", token="tok", enabled_sub_services=["mail"])
    assert (await mounted.call())["meta"][connector_adapter_settings().meta_token_key] == "tok"


async def test_with_no_reader_of_records_a_call_fails_loudly(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(command_requests, "_read_record", None)
    with pytest.raises(RuntimeError, match="nothing reads the record of command server 'acme'"):
        await mounted.call()


async def test_an_act_lists_the_server_with_the_connection_and_keeps_its_tools(mounted: _Mounted) -> None:
    kept = await mounted.list_in_an_act()
    assert [tool.name for tool in kept.tools] == ["where"]
    assert mounted.kept is kept
    for ask_server in (False, True):
        assert await list_entry(mounted.config, _no_client, _no_client, prefix="acme", ask_server=ask_server) == (
            kept.tools
        )


async def test_an_act_s_refused_listing_fails_with_the_refusal(mounted: _Mounted) -> None:
    mounted.record = _record(profile="off")
    with pytest.raises(ActListingFailedError, match="sandbox profile off is disabled"):
        await mounted.list_in_an_act()
    assert mounted.kept is None


@pytest.mark.parametrize("ask_server", [False, True])
async def test_with_no_listing_kept_the_server_waits_for_a_connection(mounted: _Mounted, ask_server: bool) -> None:
    with pytest.raises(ManagedEntryNeedsConnectionError):
        await list_entry(mounted.config, _no_client, _no_client, prefix="acme", ask_server=ask_server)


async def test_the_eviction_ends_the_server_s_processes(mounted: _Mounted) -> None:
    first = (await mounted.call())["pid"]
    assert (await mounted.call())["pid"] == first
    await ti.evict_pooled_sessions("other", FastMCPClient())
    assert (await mounted.call())["pid"] == first
    await ti.evict_pooled_sessions("acme", FastMCPClient())
    assert (await mounted.call())["pid"] != first


async def test_the_processes_end_though_the_pool_fails_to_close(
    mounted: _Mounted, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = (await mounted.call())["pid"]

    async def failing(*_: Any) -> None:
        raise RuntimeError("socket not closed")

    pool = FastMCPClient()
    monkeypatch.setattr(pool, "close_where", failing)
    with pytest.raises(RuntimeError, match="socket not closed"):
        await ti.evict_pooled_sessions("acme", pool)
    assert (await mounted.call())["pid"] != first
