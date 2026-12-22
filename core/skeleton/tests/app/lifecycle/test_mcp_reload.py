"""Targeted MCP reload/deregister: result shapes, pooled-session eviction, and the
eviction and reconcile on the serving loop when an in-process job drives the door."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.types import TextContent
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.time_testing import poll_until

from tai42_skeleton.app import instance
from tai42_skeleton.app import lifecycle as lifecycle_module
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.adapters.mcp_tool_to_func import _dispatch_with_reconnect

from ...connectors.credential_path import bind_as_serving, job_loop, owner_loop
from ._doubles import _cfg, _failed_row, _FakeMcpTool, _Mixin
from ._stdio_servers import StdioServers


async def test_reload_mcp_unknown_title_is_structured_error():
    m = _Mixin()
    m._manifest = Manifest.model_validate({})
    out = await m._reload_mcp("nope")
    assert out["title"] == "nope"
    assert out["status"] == "error"
    assert "Unknown MCP" in out["error"]


async def test_reload_mcp_success_binds_and_clears_failed():
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._failed_mcps = {"svc": _failed_row()}
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])
    out = await m._reload_mcp("svc")
    assert out["status"] == "ok"
    assert out["tools"] == ["svc_t"]
    assert "svc" not in m._failed_mcps


async def test_reload_mcp_probe_failure_records_unavailable():
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._probe_mcp = AsyncMock(side_effect=TimeoutError("slow"))
    out = await m._reload_mcp("svc")
    assert out == {"title": "svc", "status": "unavailable"}
    # A timeout with no HTTP status reads as an unreachable server, redacted message.
    assert m._failed_mcps["svc"] == {
        "status": "unavailable",
        "category": "unreachable",
        "message": "slow",
        "http_status": None,
    }


async def test_reload_failed_mcps_keeps_siblings_on_one_failure():
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("a").model_dump(), _cfg("b").model_dump()]})
    m._failed_mcps = {"a": _failed_row(), "b": _failed_row()}
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])

    # The batch probes concurrently but applies binds one server at a time; a
    # failure applying one must not discard the other's result.
    async def fake_apply(title, config, tools):
        if title == "b":
            raise RuntimeError("rebind blew up")
        return {"title": title, "status": "ok"}

    m._apply_reloaded_mcp = fake_apply
    out = await m._reload_failed_mcps()
    assert {"title": "a", "status": "ok"} in out
    assert {"title": "b", "status": "error"} in out


# -- reload evicts the pooled dispatch session --------------------------------


class _RecordingPool:
    """Stands in for the pooled ``FastMCPClient`` so a reload's session eviction is
    observable: records the loop it ran on and the match that picks the sessions it closes."""

    def __init__(self, sink: list[tuple[asyncio.AbstractEventLoop, Callable[[dict], bool]]]) -> None:
        self._sink = sink

    async def close_where(self, match: Callable[[dict], bool]) -> int:
        self._sink.append((asyncio.get_running_loop(), match))
        return 0


def _install_recording_pool(monkeypatch, sink):
    monkeypatch.setattr(lifecycle_module, "FastMCPClient", lambda: _RecordingPool(sink))


async def test_reload_evicts_every_pooled_session_of_the_title(monkeypatch):
    """A reload drops every pooled dispatch session of the title, whoever's credential keyed it, and no other."""
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])
    sink: list[tuple[asyncio.AbstractEventLoop, Callable[[dict], bool]]] = []
    _install_recording_pool(monkeypatch, sink)

    out = await m._reload_mcp("svc")

    assert out["status"] == "ok"
    ((_loop, match),) = sink
    assert match({"config": {"title": "svc", "config": {"headers": {"authorization": "Bearer a"}}}})
    assert match({"config": {"title": "svc"}})
    assert not match({"config": {"title": "other"}})


async def test_reload_eviction_driven_from_a_job_loop_runs_on_the_serving_loop(monkeypatch):
    """The ``FastMCPClient`` pools are per event loop and dispatch runs on the
    serving loop; a reload an in-process job drives from its own loop runs its body
    there (``reload_gate.run``), so the eviction reaches the real pool."""
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])
    sink: list[tuple[asyncio.AbstractEventLoop, Callable[[dict], bool]]] = []
    _install_recording_pool(monkeypatch, sink)
    monkeypatch.setattr(instance, "_app", m)

    with owner_loop() as serving_loop, job_loop() as job:
        bind_as_serving(m, serving_loop)
        out = await job.run_awaited(reload_gate.run(functools.partial(m._reload_mcp, "svc"), reimports=False))

    assert out["status"] == "ok"
    assert [loop for loop, _match in sink] == [serving_loop]


async def test_reload_eviction_failure_surfaces(monkeypatch):
    """A failed session eviction is never a quiet log-and-continue: it propagates
    out of the single-server reload op."""
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])

    class _BoomPool:
        async def close_where(self, match: Callable[[dict], bool]) -> int:
            raise RuntimeError("pool close boom")

    monkeypatch.setattr(lifecycle_module, "FastMCPClient", _BoomPool)

    with pytest.raises(RuntimeError, match="pool close boom"):
        await m._reload_mcp("svc")


async def test_reload_eviction_failure_is_recorded_with_its_cause(monkeypatch):
    """A pooled session whose close fails reaches the title's failed record with its cause, through the
    pool's own ``close_where``."""
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])

    class _DeadSessionClient(FastMCPClient):
        async def _create(self, **kwargs) -> Any:
            return object()

        async def _close(self, client: Any) -> None:
            raise httpx.ConnectError("no route to host")

    async with _DeadSessionClient().current(config={"title": "svc"}):
        pass
    monkeypatch.setattr(lifecycle_module, "FastMCPClient", _DeadSessionClient)

    with pytest.raises(ExceptionGroup):
        await m._reload_mcp("svc")
    row = m._failed_mcps["svc"]
    assert row["category"] == "unreachable"
    assert row["http_status"] is None
    assert "no route to host" in row["message"]


async def test_deregister_mcp_absent_is_idempotent():
    m = _Mixin()
    assert await m._deregister_mcp("never-bound") == {"title": "never-bound", "status": "absent"}


async def test_deregister_mcp_bound_removes_and_reports():
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc_t"}}
    out = await m._deregister_mcp("svc")
    assert out == {"title": "svc", "status": "ok", "removed": ["svc_t"]}
    assert "svc" not in m._mcp_bound_tools


async def test_deregister_mcp_forgets_health():
    """Deregistering a title clears its passive health — the title ceases to exist,
    so it leaves no residue in the process-wide health store."""
    mcp_health._HEALTH.clear()
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc_t"}}
    mcp_health.record_failure("svc", RuntimeError("down"))
    assert "svc" in mcp_health._HEALTH

    await m._deregister_mcp("svc")

    assert "svc" not in mcp_health._HEALTH


def _recording_client(closed: list[dict[str, Any]], failure: Exception | None = None) -> type[FastMCPClient]:
    """A pooled client over sessions that are their own config; a close notes its session, then raises ``failure``."""

    class _RecordingClient(FastMCPClient):
        async def _create(self, **kwargs: Any) -> Any:
            return kwargs["config"]

        async def _close(self, client: Any) -> None:
            closed.append(client)
            if failure is not None:
                raise failure

    return _RecordingClient


async def test_deregister_closes_every_pooled_session_of_the_title_and_no_others(monkeypatch):
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc_t"}}
    closed: list[dict[str, Any]] = []
    client = _recording_client(closed)
    monkeypatch.setattr(lifecycle_module, "FastMCPClient", client)
    alice, bob = ({"title": "svc", "config": {"headers": {"authorization": caller}}} for caller in ("alice", "bob"))
    other = {"title": "other"}
    for config in (alice, bob, other):
        async with client().current(config=config):
            pass

    out = await m._deregister_mcp("svc")

    assert out == {"title": "svc", "status": "ok", "removed": ["svc_t"]}
    assert closed == [alice, bob]
    await client().close(config=other)


async def _deregister(m: _Mixin) -> dict[str, Any]:
    return await m._deregister_mcp("srv")


async def _reload(m: _Mixin) -> dict[str, Any]:
    return await m._reload_mcp("srv")


@pytest.mark.usefixtures("loop_resources_released")
@pytest.mark.parametrize("door", [_deregister, _reload], ids=["deregister", "reload"])
async def test_a_tool_call_in_flight_ends_on_its_own_session_and_is_sent_once(door, stdio_servers: StdioServers):
    entry = stdio_servers.entry()
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [entry.model_dump()]})
    m._mcp_bound_tools = {"srv": {"srv_t"}}
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])
    call = asyncio.create_task(_dispatch_with_reconnect(entry, "stdio", "ping", {}, FastMCPClient(), None))
    await poll_until(lambda: stdio_servers.calls > 0)

    out = await door(m)

    assert out["status"] == "ok"
    assert not call.done()
    stdio_servers.answer_calls()
    result = await call
    assert not result.isError
    assert result.content == [TextContent(type="text", text="pong")]
    assert stdio_servers.calls == 1
    await release_loop_bound_resources()
    assert stdio_servers.running == set()


async def test_deregister_raises_a_failed_close_with_the_tools_already_gone(monkeypatch):
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc_t"}}
    unregistered: list[str] = []
    m._tool_registry.unregister_tool_base = lambda name: (unregistered.append(name), [])[1]  # type: ignore[method-assign]
    client = _recording_client([], httpx.ConnectError("no route to host"))
    monkeypatch.setattr(lifecycle_module, "FastMCPClient", client)
    async with client().current(config={"title": "svc"}):
        pass

    with pytest.raises(ExceptionGroup) as raised:
        await m._deregister_mcp("svc")

    assert [str(error) for error in raised.value.exceptions] == ["no route to host"]
    assert "svc" not in m._mcp_bound_tools
    assert unregistered == ["svc_t"]
    assert m.preset_manager.reconciled == [{"svc_t"}]  # pyright: ignore[reportAttributeAccessIssue]


async def test_deregister_driven_from_a_job_loop_reconciles_on_the_serving_loop(monkeypatch):
    """The deregister reconcile takes the ``PresetManager`` locks on the SERVING
    loop, not the loop of the in-process job that drove the door, because the door's
    body runs there (``reload_gate.run``) — so it never contends cross-loop with a
    serving-loop preset route on the same name."""
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc_t"}}
    recorded: list[asyncio.AbstractEventLoop] = []

    async def record_reconcile(affected_bases: set[str]) -> None:
        recorded.append(asyncio.get_running_loop())

    m.preset_manager.reconcile_bases = record_reconcile  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setattr(instance, "_app", m)

    with owner_loop() as serving_loop, job_loop() as job:
        bind_as_serving(m, serving_loop)
        out = await job.run_awaited(reload_gate.run(functools.partial(m._deregister_mcp, "svc"), reimports=False))

    assert out == {"title": "svc", "status": "ok", "removed": ["svc_t"]}
    assert recorded == [serving_loop]


async def test_deregister_reconcile_runs_on_the_calling_loop_without_serving_loop():
    """With no serving loop bound (a boot outside ``app_context``) nothing contends, so
    the deregister reconcile runs on the loop that awaits the door and still completes."""
    m = _Mixin()
    m._mcp_bound_tools = {"svc": {"svc_t"}}
    recorded: list[asyncio.AbstractEventLoop] = []

    async def record_reconcile(affected_bases: set[str]) -> None:
        recorded.append(asyncio.get_running_loop())

    m.preset_manager.reconcile_bases = record_reconcile  # pyright: ignore[reportAttributeAccessIssue]

    assert m.serving_loop() is None
    out = await m._deregister_mcp("svc")
    assert out == {"title": "svc", "status": "ok", "removed": ["svc_t"]}
    # Ran on the calling loop — there is no serving loop to marshal onto.
    assert recorded == [asyncio.get_running_loop()]


def test_the_mcp_doors_are_coroutines_that_run_on_the_serving_loop():
    """Each MCP door is a coroutine awaited on the serving loop itself: its probe, its
    eviction and its reconcile all run there, with no worker loop of its own."""
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._failed_mcps = {"svc": _failed_row()}
    probed_on: list[asyncio.AbstractEventLoop] = []
    reconciled_on: list[asyncio.AbstractEventLoop] = []

    async def probe(*_args: Any, **_kwargs: Any) -> list[_FakeMcpTool]:
        probed_on.append(asyncio.get_running_loop())
        return [_FakeMcpTool()]

    async def record_reconcile(affected_bases: set[str]) -> None:
        reconciled_on.append(asyncio.get_running_loop())

    m._probe_mcp = AsyncMock(side_effect=probe)
    m.preset_manager.reconcile_bases = record_reconcile  # pyright: ignore[reportAttributeAccessIssue]

    async def drive() -> tuple[asyncio.AbstractEventLoop, list[Any]]:
        loop = asyncio.get_running_loop()
        m.bind_serving_loop()
        failed = await m._reload_failed_mcps()
        reloaded = await m._reload_mcp("svc")
        deregistered = await m._deregister_mcp("svc")
        return loop, [failed, reloaded, deregistered]

    loop, (failed, reloaded, deregistered) = asyncio.run(drive())
    assert failed == [{"title": "svc", "status": "ok", "tools": ["svc_t"]}]
    assert reloaded["status"] == "ok"
    assert deregistered == {"title": "svc", "status": "ok", "removed": ["svc_t"]}
    assert probed_on == [loop, loop]
    assert reconciled_on
    assert set(reconciled_on) == {loop}


async def test_reload_mcp_unregisters_vanished_tool():
    # A re-probed MCP that no longer serves a previously-bound tool must drop it
    # from the base registry too (symmetry with deregister_mcp) — not leave it
    # stale until a full reload.
    m = _Mixin()
    m._manifest = Manifest.model_validate({"mcp": [_cfg("svc").model_dump()]})
    m._probe_mcp = AsyncMock(return_value=[_FakeMcpTool()])
    # Two tools bound before; _Mixin._mcp_tools rebinds only ``svc_t`` on reload,
    # so ``svc_old`` vanished.
    m._mcp_bound_tools = {"svc": {"svc_old", "svc_t"}}
    unregistered: list[str] = []
    m._tool_registry.unregister_tool_base = lambda name: (unregistered.append(name), [])[1]  # type: ignore[method-assign]

    out = await m._reload_mcp("svc")

    assert out["status"] == "ok"
    assert out["tools"] == ["svc_t"]
    assert unregistered == ["svc_old"]
