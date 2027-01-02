"""A command server's process: started in its person's session, used again while it stands, ended on this worker."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp.types import TextContent
from pydantic import SecretStr
from tai42_contract.connectors.providers import McpServerDescriptor
from tai42_contract.errors import ClientConnectError, ClientRequestNotRunError
from tai42_contract.sandbox import SandboxError, SandboxRefusedError, SandboxSessionSpec
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.process_testing import process_is_gone
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until, poll_until

from tai42_skeleton.connectors.command_server import offer, process_call
from tai42_skeleton.connectors.command_server.asking import CommandServer, ConnectionAsking, OwnerAsking
from tai42_skeleton.connectors.command_server.process_call import end_server_processes, use_server_process
from tai42_skeleton.connectors.command_server.server_process import ServerProcess, ServerStart
from tai42_skeleton.connectors.command_server.session_identity import command_session_labels, command_workspace_key
from tai42_skeleton.tools.mcp_start import McpStartPending

from ._servers import WRITTEN, command_server, connection_asking, owner_asking
from .conftest import CommandSandbox

pytestmark = pytest.mark.usefixtures("serving_here")

_KEY = command_workspace_key("alice", "default")


@pytest.fixture(autouse=True)
async def processes_ended(provider: CommandSandbox) -> AsyncIterator[None]:
    """Every process a test left pooled ends with it."""
    yield
    await release_loop_bound_resources()


class Specs:
    """The spec of a person's session under a profile, each asking counted; ``gate`` holds one back."""

    def __init__(self, person: str = "alice", *, ttl_seconds: int = 1800) -> None:
        self.asked = 0
        self.gate = asyncio.Event()
        self.gate.set()
        self._person = person
        self._ttl_seconds = ttl_seconds

    async def __call__(self) -> SandboxSessionSpec:
        self.asked += 1
        await park_until(self.gate)
        return SandboxSessionSpec(
            image="registry.test/mcp@sha256:" + "a" * 64,
            workspace_key=command_workspace_key(self._person, "default"),
            durability="persistent",
            home_path="/home/sandbox",
            ttl_seconds=self._ttl_seconds,
            labels=command_session_labels(self._person, "default"),
        )


def _start(
    spec: Any,
    *,
    server: CommandServer | None = None,
    person: str = "alice",
    connection: str = "c-1",
    written: datetime = WRITTEN,
) -> ServerStart:
    asking = ConnectionAsking(
        server=server or command_server(),
        person=person,
        connection_id=connection,
        credential_written_at=written,
        env={"GIVEN": SecretStr("alice's")},
    )
    return ServerStart(asking=asking, spec=spec)


async def _ask(process: ServerProcess) -> dict[str, Any]:
    result = await process.call_tool_mcp("where", {})
    content = result.content[0]
    assert isinstance(content, TextContent)
    return json.loads(content.text)


async def _ran_as(start: ServerStart, *, wait: float | None = None) -> dict[str, Any]:
    return await use_server_process(start, _ask, wait=wait)


async def _pid(start: ServerStart) -> int:
    return (await _ran_as(start))["pid"]


async def test_a_second_use_runs_in_the_process_the_first_started(provider: CommandSandbox) -> None:
    specs = Specs()
    start = _start(specs, server=command_server("acme", "run.py", files={"run.py": "print()"}))
    first = await _ran_as(start)
    assert first["env"] == {"HOME": "/home/sandbox", "LAUNCHED": "launch", "GIVEN": "alice's"}
    assert (
        await _pid(_start(specs, server=command_server("acme", "run.py", files={"run.py": "print()"}))) == first["pid"]
    )
    assert specs.asked == 1
    runtime = provider.runtime_of(_KEY)
    assert runtime.started_in == [f"/ws/{_KEY}/mcp-command/acme"]
    [argv] = runtime.started_with
    assert runtime.files[argv[-1]] == b"print()"


async def test_each_use_starts_the_session_s_idle_time_anew(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = _start(Specs())
    await _ran_as(start)
    used_at = provider._now() + timedelta(seconds=600)
    monkeypatch.setattr(provider, "_now", lambda: used_at)
    await _ran_as(start)
    assert (await provider.list_sessions())[0].expires_at == used_at + timedelta(seconds=1800)


async def test_a_person_s_servers_run_in_one_session_and_a_session_awake_asks_no_spec(
    provider: CommandSandbox,
) -> None:
    specs = Specs()
    pids = {
        await _pid(_start(specs)),
        await _pid(_start(specs, connection="c-2")),
        await _pid(_start(specs, server=command_server("other"))),
    }
    assert len(pids) == 3
    assert specs.asked == 1
    assert provider.created_keys == [_KEY]


async def test_a_credential_written_anew_starts_a_process_of_its_own() -> None:
    specs = Specs()
    first = await _pid(_start(specs))
    assert await _pid(_start(specs, written=WRITTEN + timedelta(seconds=1))) != first


def _launched(**fields: Any) -> CommandServer:
    """The server ``acme``, its launch ``fields`` over one of a command, an argument, an environment and a file."""
    launch = {"command": "run", "args": ["one"], "env": {"MODE": "plain-mode"}, "files": {"a.py": "plain-text"}}
    return dataclasses.replace(command_server(), launch=McpServerDescriptor(type="sandbox", **{**launch, **fields}))


@pytest.mark.parametrize(
    "other",
    [
        owner_asking(_launched(command="walk"), prepared={"a.lock": "kept-text"}),
        owner_asking(_launched(args=["two"]), prepared={"a.lock": "kept-text"}),
        owner_asking(_launched(env={"MODE": "other-mode"}), prepared={"a.lock": "kept-text"}),
        owner_asking(_launched(files={"a.py": "other-text"}), prepared={"a.lock": "kept-text"}),
        owner_asking(_launched(), prepared={"a.lock": "other-text"}),
        owner_asking(dataclasses.replace(_launched(), connector_id="acme-2"), prepared={"a.lock": "kept-text"}),
    ],
    ids=["command", "argument", "environment", "file", "prepared file", "directory"],
)
def test_a_start_from_anything_else_is_another_process_s(other: OwnerAsking) -> None:
    one, same = (
        ServerStart(asking=owner_asking(_launched(), prepared={"a.lock": "kept-text"}), spec=Specs()) for _ in range(2)
    )
    assert one.identity() == same.identity()
    assert ServerStart(asking=other, spec=Specs()).identity() != one.identity()


def test_a_connection_s_values_are_part_of_what_its_process_is_started_from_and_are_not_told() -> None:
    one, other = (
        ServerStart(asking=connection_asking(_launched(), env={"KEY": SecretStr(value)}), spec=Specs()).identity()
        for value in ("first-value", "second-value")
    )
    assert one != other
    for text in ("first-value", "plain-mode", "plain-text"):
        assert text not in json.dumps(one)


async def test_a_call_of_another_launch_is_answered_by_a_process_of_its_own() -> None:
    specs = Specs()
    first = await _pid(_start(specs))
    assert await _pid(_start(specs, server=command_server("acme", "other"))) != first
    assert await _pid(_start(specs)) == first


async def test_a_start_waits_for_no_start_of_another_launch_in_its_directory(
    provider: CommandSandbox, tmp_path: Path
) -> None:
    specs = Specs()
    answers = tmp_path / "answers"
    held = command_server("acme", "hold-until", str(answers))
    first = asyncio.create_task(_pid(_start(specs, server=held)))
    await poll_until(lambda: bool(provider.sessions) and len(provider.runtime_of(_KEY).started_in) == 1)
    joined = asyncio.create_task(_pid(_start(specs, server=held)))
    corrected = asyncio.create_task(_pid(_start(specs, connection="c-2")))
    started_in = provider.runtime_of(_KEY).started_in
    await poll_until(lambda: len(started_in) == 2)
    second = await corrected
    assert not first.done()
    answers.touch()
    assert await first == await joined != second
    assert started_in == [f"/ws/{_KEY}/mcp-command/acme"] * 2


async def test_each_start_in_one_directory_runs_the_files_of_its_own_launch(
    provider: CommandSandbox, tmp_path: Path
) -> None:
    specs = Specs()
    answers = tmp_path / "answers"
    launches = [command_server("acme", "run.py", "hold-until", str(answers), files={"run.py": t}) for t in ("1", "2")]
    starts = [asyncio.create_task(_pid(_start(specs, server=server))) for server in launches]
    await poll_until(lambda: bool(provider.sessions) and len(provider.runtime_of(_KEY).started_in) == 2)
    runtime = provider.runtime_of(_KEY)
    directory = f"/ws/{_KEY}/mcp-command/acme"
    ran = [argv[2] for argv in runtime.started_with]
    assert sorted(runtime.files[path] for path in ran) == [b"1", b"2"]
    assert sorted(path for path in runtime.files if path.startswith(directory)) == sorted(ran)
    assert len(runtime.written) == 2
    answers.touch()
    assert len(set(await asyncio.gather(*starts))) == 2


async def test_a_connection_with_a_new_owner_runs_in_the_new_owner_s_session(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _pid(_start(Specs("alice")))
    first_session = (await provider.list_sessions())[0]
    used_at = provider._now() + timedelta(seconds=600)
    monkeypatch.setattr(provider, "_now", lambda: used_at)
    moved = _start(Specs("bob"), person="bob")
    second = await _pid(moved)
    assert second != first
    assert await _pid(moved) == second
    bob_s = command_workspace_key("bob", "default")
    assert provider.runtime_of(bob_s).started_in == [f"/ws/{bob_s}/mcp-command/acme"]
    ends = {session.workspace_key: session.expires_at for session in await provider.list_sessions()}
    assert ends.keys() == {_KEY, bob_s}
    assert ends[_KEY] == first_session.expires_at


async def test_an_owner_s_server_runs_in_the_owner_s_session_over_its_prepared_files(provider: CommandSandbox) -> None:
    asking = OwnerAsking(
        server=command_server("acme", "a.txt", "b.txt", files={"a.txt": "launch", "b.txt": "launch"}, owner="bob"),
        listed_at=WRITTEN,
        prepared={"b.txt": "prepared"},
    )
    ran = await _ran_as(ServerStart(asking=asking, spec=Specs("bob")))
    assert ran["env"]["GIVEN"] == "launch"
    key = command_workspace_key("bob", "default")
    runtime = provider.runtime_of(key)
    [argv] = runtime.started_with
    given, kept = argv[-2:]
    directory = f"/ws/{key}/mcp-command/acme"
    assert re.fullmatch(rf"{directory}\.files-[0-9a-f]{{64}}/a\.txt", given)
    assert re.fullmatch(rf"{directory}\.prepared-[0-9a-f]{{64}}/b\.txt", kept)
    held = {path: text for path, text in runtime.files.items() if path.startswith(directory)}
    assert held == {given: b"launch", kept: b"prepared"}


async def test_a_process_not_used_for_the_session_s_idle_time_ends() -> None:
    pid = await _pid(_start(Specs(ttl_seconds=1)))
    assert await process_is_gone(pid)


async def test_the_end_of_a_title_s_processes_leaves_every_other_title_s() -> None:
    specs = Specs()
    ended = [await _pid(_start(specs)), await _pid(_start(specs, connection="c-2"))]
    kept = await _pid(_start(specs, server=command_server("other")))
    await end_server_processes("acme")
    assert all([await process_is_gone(pid) for pid in ended])
    assert await _pid(_start(specs, server=command_server("other"))) == kept
    assert await _pid(_start(specs)) not in ended


@pytest.mark.parametrize("ended", ["asleep", "destroyed"])
async def test_a_use_that_finds_its_session_ended_was_not_run_and_the_next_starts_anew(
    provider: CommandSandbox, ended: str
) -> None:
    specs = Specs()
    first = await _pid(_start(specs))
    session_id = (await provider.list_sessions())[0].id
    if ended == "asleep":
        await provider.sleep_session(session_id)
    else:
        await provider.destroy_session(session_id)
    assert await process_is_gone(first)
    with pytest.raises(ClientRequestNotRunError):
        await _ran_as(_start(specs))
    assert await _pid(_start(specs)) != first
    assert specs.asked == 2


async def test_a_caller_that_stops_waiting_leaves_the_start_to_the_next(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SANDBOX_CREATE_TIMEOUT_SECONDS", "45")
    reset_all_settings()
    specs = Specs()
    specs.gate.clear()
    server = command_server(probe_timeout_seconds=75.0)
    with pytest.raises(McpStartPending) as pending:
        await _ran_as(_start(specs, server=server), wait=0.05)
    assert str(pending.value) == (
        "MCP server 'acme' start still in progress after 0.05s; it continues up to the start budget 120.0s"
    )
    cancelled = asyncio.create_task(_ran_as(_start(specs)))
    joined = asyncio.create_task(_ran_as(_start(specs)))
    await asyncio.sleep(0)
    cancelled.cancel()
    with caplog.at_level(logging.INFO, logger=process_call.__name__):
        specs.gate.set()
        await joined
    assert specs.asked == 1
    assert len(provider.runtime_of(_KEY).started_in) == 1
    assert "MCP server 'acme' started after its caller stopped waiting" in caplog.messages


async def test_a_start_past_its_budget_fails_as_a_server_that_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_call, "start_lifetime", lambda _server: 0.05)
    specs = Specs()
    specs.gate.clear()
    with pytest.raises(ClientConnectError, match=r"did not start within the start budget 0\.05s"):
        await _ran_as(_start(specs))


async def test_a_start_waits_for_a_session_another_is_creating(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    specs = Specs()
    creating, may_end = asyncio.Event(), asyncio.Event()
    create_compute = provider._create_compute

    async def held(*args: Any) -> Any:
        creating.set()
        await park_until(may_end)
        return await create_compute(*args)

    monkeypatch.setattr(provider, "_create_compute", held)
    other = asyncio.create_task(provider.create_session(await specs()))
    await park_until(creating)
    use = asyncio.create_task(_ran_as(_start(specs)))
    await asyncio.sleep(0.05)
    assert not use.done()
    may_end.set()
    await other
    await use
    assert specs.asked == 1
    assert provider.created_keys == [_KEY]


async def test_a_refused_start_raises_the_refusal() -> None:
    class OutOfReachError(Exception):
        pass

    async def out_of_reach() -> SandboxSessionSpec:
        raise OutOfReachError("sandbox profile small is disabled")

    async def refused() -> SandboxSessionSpec:
        raise SandboxRefusedError("the network is above the person's reach")

    with pytest.raises(OutOfReachError, match="is disabled"):
        await _ran_as(_start(out_of_reach))
    with pytest.raises(SandboxRefusedError, match="above the person's reach"):
        await _ran_as(_start(refused))


async def test_a_start_where_the_offer_is_gone_is_refused_with_its_line(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider.isolation = ("none",)

    async def refusal() -> str:
        return "one member alone"

    monkeypatch.setattr(offer, "command_server_refusal", refusal)
    specs = Specs()
    with pytest.raises(SandboxRefusedError, match="one member alone"):
        await _ran_as(_start(specs))
    assert specs.asked == 0


async def test_a_failed_create_and_a_process_that_exits_fail_the_start(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ClientConnectError, match="MCP server 'acme' did not start in its sandbox"):
        await _ran_as(_start(Specs(), server=command_server("acme", "exit-at-once")))
    await provider.sleep_session((await provider.list_sessions())[0].id)

    async def failing(*_: Any) -> Any:
        raise SandboxError("the engine is down")

    monkeypatch.setattr(provider, "_create_compute", failing)
    with pytest.raises(ClientConnectError, match="the engine is down"):
        await _ran_as(_start(Specs()))


async def test_a_use_from_another_loop_of_the_worker_finds_the_same_process() -> None:
    start = _start(Specs())
    pid = await _pid(start)
    elsewhere = asyncio.create_task(asyncio.to_thread(asyncio.run, _ran_as(start)))
    await poll_until(elsewhere.done)
    assert (await elsewhere)["pid"] == pid
