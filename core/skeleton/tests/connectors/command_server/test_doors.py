"""The call's door and the listing's: what each runs, what a refusal reads, and a process that is gone."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.errors import ClientConnectError, ClientRequestNotRunError, ErrorKind, error_kind
from tai42_contract.sandbox import SandboxError
from tai42_kit.time_testing import park_until

from tai42_skeleton.connectors.command_server import call_meta, doors
from tai42_skeleton.connectors.command_server.doors import call_command_server, list_command_server
from tai42_skeleton.connectors.command_server.refusals import CommandServerRefusedError
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key
from tai42_skeleton.connectors.settings import connector_adapter_settings
from tai42_skeleton.operations.errors import ConflictError

from ._servers import answered, command_server, connection_asking, owner_asking
from .conftest import CommandSandbox, Deployment

pytestmark = pytest.mark.usefixtures("deployment")


async def test_a_call_runs_in_the_connection_owner_s_session_with_its_credential() -> None:
    asking = connection_asking(access_token=SecretStr("tok"))
    ran = answered(await call_command_server(asking, "where", {"a": 1}))
    assert ran["env"]["GIVEN"] == "alice's"
    assert ran["arguments"] == {"a": 1}
    assert ran["meta"][connector_adapter_settings().meta_token_key] == "tok"


async def test_a_call_waits_its_servers_call_timeout_for_a_start_and_for_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[float | None] = []

    class _Process:
        async def call_tool_mcp(self, *_: Any, timeout: float, **__: Any) -> None:
            waited.append(timeout)

    async def use(_start: Any, call: Any, *, wait: float | None) -> None:
        waited.append(wait)
        await call(_Process())

    monkeypatch.setattr(doors, "use_server_process", use)
    await call_command_server(connection_asking(command_server(call_timeout_seconds=600.0)), "where", {})
    assert waited == [600.0, 600.0]


async def test_calls_and_a_listing_in_the_idle_window_share_one_process_and_read_the_profile_once(
    provider: CommandSandbox, deployment: Deployment
) -> None:
    asking = connection_asking()
    assert [tool.name for tool in await list_command_server(asking)] == ["where"]
    pids = {answered(await call_command_server(asking, "where", {}))["pid"] for _ in range(3)}
    assert len(pids) == 1
    assert provider.created_keys == [command_workspace_key("alice", "default")]
    assert deployment.profile_reads == ["default"]


async def test_an_owner_s_server_runs_in_the_owner_s_session(provider: CommandSandbox) -> None:
    ran = answered(await call_command_server(owner_asking(), "where", {}))
    assert ran["env"]["GIVEN"] == "launch"
    assert ran["meta"]["tai42/connections"] == ran["meta"]["tai42/variables"] == {}
    assert ran["meta"]["tai42/call"]
    assert provider.created_keys == [command_workspace_key("carol", "default")]


@pytest.mark.parametrize(
    ("profile", "text", "kind"),
    [
        ("off", "sandbox profile off is disabled", ErrorKind.CONFLICT),
        ("old", "sandbox profile old does not exist (deleted)", ErrorKind.NOT_FOUND),
        ("small", "this provider does not enforce the resource caps cpu, memory_mb", ErrorKind.BAD_INPUT),
    ],
)
async def test_a_refused_start_tells_the_call_and_the_listing_why(profile: str, text: str, kind: ErrorKind) -> None:
    asking = connection_asking(command_server(profile=profile))
    for refusing in (call_command_server(asking, "where", {}), list_command_server(asking)):
        with pytest.raises(CommandServerRefusedError) as refused:
            await refusing
        assert str(refused.value) == text
        assert error_kind(refused.value) is kind


async def test_a_call_the_owner_s_records_refuse_starts_nothing(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_: Any, **__: Any) -> dict[str, str]:
        raise ConflictError("Acme cannot read TOKEN: has no value")

    monkeypatch.setattr(call_meta, "resolve_variables", refused)
    with pytest.raises(CommandServerRefusedError, match=r"^Acme cannot read TOKEN: has no value$"):
        await call_command_server(owner_asking(variables=["TOKEN"]), "where", {})
    assert provider.created_keys == []


async def test_a_listing_that_finds_its_process_gone_starts_it_anew_and_a_call_is_told_it_was_not_run(
    provider: CommandSandbox,
) -> None:
    asking = connection_asking()
    first = answered(await call_command_server(asking, "where", {}))["pid"]
    await provider.sleep_session((await provider.list_sessions())[0].id)
    assert [tool.name for tool in await list_command_server(asking)] == ["where"]
    second = answered(await call_command_server(asking, "where", {}))["pid"]
    assert second != first
    await provider.sleep_session((await provider.list_sessions())[0].id)
    with pytest.raises(ClientRequestNotRunError):
        await call_command_server(asking, "where", {})
    assert answered(await call_command_server(asking, "where", {}))["pid"] != second


async def test_a_listing_whose_start_fails_starts_once(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[object] = []

    async def failing(*args: Any) -> Any:
        asked.append(args)
        raise SandboxError("the engine is down")

    monkeypatch.setattr(provider, "_create_compute", failing)
    with pytest.raises(ClientConnectError, match="the engine is down"):
        await list_command_server(connection_asking())
    assert len(asked) == 1


async def test_a_listing_whose_caller_stops_waiting_leaves_the_server_up_for_the_next(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    starting, may_end = asyncio.Event(), asyncio.Event()
    create_compute = provider._create_compute

    async def held(*args: Any) -> Any:
        starting.set()
        await park_until(may_end)
        return await create_compute(*args)

    monkeypatch.setattr(provider, "_create_compute", held)
    asking = connection_asking()
    given_up = asyncio.create_task(list_command_server(asking))
    await park_until(starting)
    given_up.cancel()
    with pytest.raises(asyncio.CancelledError):
        await given_up
    joined = asyncio.create_task(list_command_server(asking))
    await asyncio.sleep(0)
    may_end.set()
    assert [tool.name for tool in await joined] == ["where"]
    assert len(provider.created_keys) == 1
