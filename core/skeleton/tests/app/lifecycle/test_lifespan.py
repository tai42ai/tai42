"""Worker lifespan resource teardown, the ``app_context`` startup-failure abort and the state its exit leaves."""

from __future__ import annotations

import asyncio
import logging
import re
from unittest.mock import AsyncMock, MagicMock

import mcp
import pytest
from tai42_kit.compute import ComputePoolUnavailableError, compute_pool, stop_compute_pool
from tai42_kit.time_testing import WAIT_TIMEOUT_S, wait_reached

from tai42_skeleton.manifest import Manifest

from ..._fakes.client_sessions import StalledSession
from ...connectors import mcp_fakes
from ._credential_app import AppHarness, bound
from ._doubles import _Mixin


def _teardown_mixin(monkeypatch):
    """A mixin with the kit's loop-bound release and the monitoring stubbed in the lifecycle
    module namespace, so ``_teardown_resources`` is observable without real resources.

    ``steps`` notes each step as it runs, in order."""
    m = _Mixin()
    steps: list[str] = []
    release = AsyncMock(side_effect=lambda: steps.append("loop-bound kit resources"))
    writer = MagicMock()
    writer.flush.side_effect = lambda: steps.append("monitoring flush")
    monkeypatch.setattr("tai42_skeleton.app.lifecycle.lifespan.release_loop_bound_resources", release)
    monkeypatch.setattr("tai42_skeleton.app.lifecycle.lifespan.get_monitoring", lambda: MagicMock(writer=writer))
    return m, steps, release, writer


def test_teardown_resources_releases_the_kits_loop_bound_resources_then_flushes(monkeypatch, caplog):
    m, steps, release, writer = _teardown_mixin(monkeypatch)
    with caplog.at_level(logging.INFO, logger="tai42_skeleton.app.lifecycle.lifespan"):
        asyncio.run(m._teardown_resources())
    release.assert_awaited_once_with()
    writer.flush.assert_called_once_with()
    assert steps == ["loop-bound kit resources", "monitoring flush"]
    assert [r.getMessage() for r in caplog.records] == ["shutdown teardown finished: every step ran"]


def test_teardown_resources_stops_the_processs_compute_pool(monkeypatch):
    m, _steps, _release, _writer = _teardown_mixin(monkeypatch)
    pool = compute_pool()
    try:
        asyncio.run(m._teardown_resources())
        with pytest.raises(ComputePoolUnavailableError, match="was stopped"):
            asyncio.run(pool.run(abs, -1))
        assert compute_pool() is not pool
    finally:
        stop_compute_pool()


def test_teardown_resources_flushes_when_the_kit_release_raises_then_raises_the_one_failure(monkeypatch):
    # A failing kit release must not skip the flush; the failure is raised once the last step ran.
    m, _steps, release, writer = _teardown_mixin(monkeypatch)
    release.side_effect = RuntimeError("checkpoint boom")

    with pytest.raises(RuntimeError, match="checkpoint boom"):
        asyncio.run(m._teardown_resources())

    writer.flush.assert_called_once_with()


def test_teardown_resources_raises_several_failures_together(monkeypatch):
    m, _steps, release, writer = _teardown_mixin(monkeypatch)
    release.side_effect = RuntimeError("checkpoint boom")
    writer.flush.side_effect = OSError("flush boom")

    with pytest.raises(ExceptionGroup, match="shutdown teardown failed") as ei:
        asyncio.run(m._teardown_resources())

    assert [type(e) for e in ei.value.exceptions] == [RuntimeError, OSError]


def test_teardown_resources_lets_a_cancellation_through_and_logs_the_failures_before_it(monkeypatch, caplog):
    # A cancellation is no step failure: it propagates as itself, a failure collected before it
    # is logged rather than lost, and a WARNING names the step it cut short and the steps that
    # never ran.
    m, _steps, release, writer = _teardown_mixin(monkeypatch)
    release.side_effect = RuntimeError("pool boom")
    writer.flush.side_effect = asyncio.CancelledError

    with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
        asyncio.run(m._teardown_resources())

    logged = [r.exc_info[1] for r in caplog.records if r.levelno == logging.ERROR and r.exc_info]
    assert [str(e) for e in logged] == ["pool boom"]
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warned == [
        "shutdown teardown cut short by CancelledError during monitoring flush, which did not finish; never ran: none"
    ]


def test_app_context_startup_handler_failure_raises(monkeypatch):
    # The startup path runs the handlers with raise_on_error: a failed startup
    # handler must abort the boot loudly, never yield a healthy-looking
    # half-initialized app.
    m, *_ = _teardown_mixin(monkeypatch)

    async def start(manifest):
        return None

    monkeypatch.setattr(m, "start", start)

    @m._on_startup
    async def boom():
        raise RuntimeError("startup boom")

    async def run():
        async with m.app_context(Manifest.model_validate({})):
            pass  # pragma: no cover — startup fails before the body runs

    with pytest.raises(RuntimeError, match=r"lifecycle handlers failed.*startup boom"):
        asyncio.run(run())


def test_a_leftover_ready_file_is_gone_while_the_tools_are_built_and_back_once_ready(monkeypatch, tmp_path):
    from tai42_skeleton.app import instance

    # What a process killed hard leaves behind in its container.
    ready_file = tmp_path / "ready"
    ready_file.write_text("ready\n")
    monkeypatch.setenv("TAI_READY_SENTINEL_PATH", str(ready_file))
    present_while_building: list[bool] = []
    real_start = instance.app.start

    async def start(manifest):
        present_while_building.append(ready_file.exists())
        await real_start(manifest)
        present_while_building.append(ready_file.exists())

    monkeypatch.setattr(instance.app, "start", start)
    monkeypatch.setattr(instance.app, "_boot_ready", asyncio.Event())

    async def run():
        async with instance.app.app_context(Manifest.model_validate({})):
            # What the first resync of a worker on a bus does; this app is on none.
            instance.app._mark_boot_ready()
            assert ready_file.exists()

    asyncio.run(run())
    assert present_while_building == [False, False]
    assert not ready_file.exists()


def test_a_leftover_ready_file_that_cannot_be_removed_refuses_the_start(monkeypatch, tmp_path):
    from tai42_skeleton.app import instance

    # A directory at the path is no file to remove: the probe would read ready with no tool built.
    monkeypatch.setenv("TAI_READY_SENTINEL_PATH", str(tmp_path))

    async def run():
        async with instance.app.app_context(Manifest.model_validate({})):
            pass  # pragma: no cover — the start is refused before the body runs

    with pytest.raises(OSError, match=re.escape(str(tmp_path))):
        asyncio.run(run())


def test_the_lifespan_exit_leaves_no_state_of_the_generation_it_served(monkeypatch):
    from tai42_skeleton.app import instance

    tool = mcp.types.Tool(name="send", inputSchema={"type": "object", "properties": {}})
    monkeypatch.setattr(instance.app, "_probe_mcp", AsyncMock(return_value=[tool]))
    manifest = Manifest.model_validate(
        {"mcp": [{"title": "acme", "include": [], "config": {"type": "http", "url": "http://x/mcp"}}]}
    )

    async def run():
        async with instance.app.app_context(manifest):
            assert instance.app._mcp_bound_tools == {"acme": {"acme__send"}}
            instance.app._failed_mcps["other"] = {"status": "unavailable", "category": "error", "message": "m"}

    asyncio.run(run())

    # A later reader in this process sees no bound title, listing, record or manifest of that generation.
    assert instance.app._manifest is None
    assert instance.app._mcp_bound_tools == {}
    assert instance.app._mcp_listed_tools == {}
    assert instance.app._failed_mcps == {}


def test_a_later_app_context_on_the_same_loop_leases_a_pooled_client_anew_and_its_exit_releases_it():
    from tai42_kit.clients import PooledClient

    from tai42_skeleton.app import instance

    events: list[str] = []

    class _ProbeClient(PooledClient[str]):
        async def _create(self, **kwargs: object) -> str:
            return str(kwargs["context"])

        async def _close(self, client: str) -> None:
            events.append(f"closed {client}")

    async def run():
        for context in ("first", "second"):
            async with (
                instance.app.app_context(Manifest.model_validate({})),
                _ProbeClient().current(context=context) as client,
            ):
                events.append(f"leased {client}")
            events.append(f"exited {context}")

    asyncio.run(run())

    assert events == [
        "leased first",
        "closed first",
        "exited first",
        "leased second",
        "closed second",
        "exited second",
    ]


async def test_the_stop_ends_a_notice_whose_client_reads_nothing():
    from tai42_skeleton.app import instance

    stalled = StalledSession()
    async with asyncio.timeout(WAIT_TIMEOUT_S), instance.app.app_context(Manifest.model_validate({})):
        registry = instance.app._session_registry
        registry.track(stalled)
        await registry.emit_list_changed("tool")
        await wait_reached(stalled.asked, "the notice to the client that reads nothing")

    assert registry._sends == set()
    assert stalled.told == 0


def test_the_lifespan_binds_the_refresh_owner_to_its_serving_loop_and_closes_it_at_shutdown():
    from tai42_skeleton.app import instance
    from tai42_skeleton.connectors.runtime import refresh_owner

    seen: dict[str, bool] = {}

    async def run():
        async with instance.app.app_context(Manifest.model_validate({})):
            seen["live"] = refresh_owner.is_live()
            seen["serving_loop"] = refresh_owner._loop is asyncio.get_running_loop()
        seen["live_after"] = refresh_owner.is_live()

    asyncio.run(run())
    assert seen == {"live": True, "serving_loop": True, "live_after": False}


# -- a boot binds no principal and resolves no credential -----------------------------------------
#
# Boot lists with no principal bound, so a server that demands a credential stays unbound and no
# connection is read or refreshed for it, by the listing or by the step that follows it. See
# ``_credential_app``.


def _spy_reprobe(monkeypatch) -> list[set[str]]:
    from tai42_skeleton.app.lifecycle.mcp_reprobe import McpReprobeMixin

    snapshots: list[set[str]] = []
    original = McpReprobeMixin._probe_and_apply_failed

    async def spy(self, snapshot):
        snapshots.append(set(snapshot))
        return await original(self, snapshot)

    monkeypatch.setattr(McpReprobeMixin, "_probe_and_apply_failed", spy)
    return snapshots


def test_a_boot_resolves_no_credential_and_leaves_a_protected_entry_unbound(monkeypatch, path):
    from tai42_skeleton.app import instance

    harness = AppHarness(monkeypatch, path)
    other = harness.other_connection("connected")
    path.connect(expires_in=-5)
    path.mcp.reset(mcp_fakes.bearer_only("at-new"))
    path.token_endpoint()
    snapshots = _spy_reprobe(monkeypatch)

    async def run():
        async with instance.app.app_context(harness.manifest()):
            for title in (harness.title, other):
                assert not bound(title)
                assert instance.app._failed_mcps[title]["category"] == "auth"

    asyncio.run(run())
    assert snapshots == []  # boot re-probes nothing: the loop's first pass waits its interval
    assert (path.store.usable_reads, path.loads, path.locks, path.token_requests, path.store.writes) == (0, 0, 0, 0, 0)


def test_an_entry_that_fails_the_server_check_is_not_resolved_at_boot(monkeypatch, path):
    from tai42_skeleton.app import instance

    harness = AppHarness(monkeypatch, path)
    forged = harness.forged()
    path.connect(expires_in=-5)
    path.mcp.reset(mcp_fakes.bearer_only("at-new"))
    path.token_endpoint()

    async def run():
        async with instance.app.app_context(harness.manifest()):
            assert forged.title in instance.app._failed_mcps

    asyncio.run(run())
    assert path.loads == 0
    assert path.token_requests == 0
