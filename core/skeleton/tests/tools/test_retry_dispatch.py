"""A tool call's retry level at the ``run_tool`` seam: the invocation alone is made again, the dispatch is one."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from typing import Annotated, Any
from unittest.mock import MagicMock

import pytest
from pydantic import AfterValidator
from tai42_contract.app import tai42_app
from tai42_contract.connectors.call import call_connection
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.monitoring import Monitoring
from tai42_contract.retry import FailureState, RetryLevel, note_failure_state
from tai42_contract.tools import ClientToolError

from tai42_skeleton.app import server as server_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.runtime.resolver import resolve_connection
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring import NoOpMonitoring, get_monitoring, init_monitoring
from tai42_skeleton.monitoring import registry as monitoring_registry
from tai42_skeleton.tools.binding import call_connection as call_connection_module
from tai42_skeleton.tools.binding.facet import ToolBinding
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.async_returning import async_returning
from .._fakes.function_tool import function_tool_running
from .._fakes.mcp_surface import clean_server
from .._fakes.resolved_connection import resolved_connection
from .._fakes.run_index_store import RecordingRunIndexStore
from .conftest import client_tool_handle

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")

_served = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "every_preset_has_an_owner",
    "preset_manager_restored",
)


def _binding_for(fn: Callable[..., Any], *, connector: str | None = None) -> ToolBinding:
    app_mock = MagicMock(spec=server_module.TaiMCP)
    # With no connector named by the tool's item, no connection is resolved for it.
    app_mock._manifest.connector_of_module.return_value = connector
    app_mock.preset_manager.is_registered.return_value = False
    binding = ToolBinding(app_mock)
    app_mock._tool_binding = binding
    tai42_app.bind(app_mock)
    binding.get_tool = async_returning(function_tool_running(fn))
    return binding


def _failing_once(state: FailureState | None = None) -> tuple[Callable[[int], int], list[int]]:
    """A tool that fails its first call, ``state`` noted, then answers twice its argument; and the calls it took."""
    calls: list[int] = []

    def failing_once(x: int) -> int:
        calls.append(x)
        if len(calls) == 1:
            if state is not None:
                note_failure_state(state)
            raise RuntimeError("it broke")
        return x * 2

    return failing_once, calls


async def test_a_call_that_names_no_level_is_made_again_only_where_the_tool_was_never_reached() -> None:
    never_reached, calls = _failing_once(FailureState.NEVER_REACHED)
    assert await _binding_for(never_reached).run_tool("probe", {"x": 7}) == 14
    assert calls == [7, 7]

    ran, calls = _failing_once()
    with pytest.raises(RuntimeError, match="it broke"):
        await _binding_for(ran).run_tool("probe", {"x": 7})
    assert calls == [7]


async def test_a_call_is_dispatched_at_the_level_its_door_passes() -> None:
    never_reached, calls = _failing_once(FailureState.NEVER_REACHED)
    with pytest.raises(RuntimeError, match="it broke"):
        await _binding_for(never_reached).run_tool("probe", {"x": 7}, retry=RetryLevel.NEVER)
    assert calls == [7]

    ran, calls = _failing_once()
    assert await _binding_for(ran).run_tool("probe", {"x": 7}, retry=RetryLevel.RETURNED_FAILURE) == 14
    assert calls == [7, 7]


def _resolving(monkeypatch: pytest.MonkeyPatch, *answers: str | Exception) -> list[str | Exception]:
    """Resolve the connection of each attempt to the next of ``answers``, a token or a refusal."""
    left = list(answers)

    async def resolve(*_named: Any, **_admitted: Any) -> ResolvedConnection:
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return resolved_connection("acme-1", "acme", token=answer)

    monkeypatch.setattr(call_connection_module, "resolve_connection", resolve)
    return left


async def test_each_attempt_of_a_connector_s_tool_is_made_with_the_connection_as_it_is_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left = _resolving(monkeypatch, "stale", "fresh")
    sent: list[str] = []

    def send(x: int) -> int:
        token = call_connection().credential.access_token
        assert token is not None
        sent.append(token.get_secret_value())
        if sent == ["stale"]:
            note_failure_state(FailureState.NEVER_REACHED)
            raise RuntimeError("the sign-in expired")
        return x * 2

    assert await _binding_for(send, connector="acme").run_tool("probe", {"x": 7}) == 14
    assert (sent, left) == (["stale", "fresh"], [])


async def test_a_connection_refused_before_the_tool_is_resolved_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = ConnectionRefusedByResolverError("the store did not answer")
    left = _resolving(monkeypatch, refusal, "fresh", refusal, refusal, refusal)
    binding = _binding_for(lambda x: x * 2, connector="acme")
    assert await binding.run_tool("probe", {"x": 7}) == 14
    assert len(left) == 3
    with pytest.raises(ConnectionRefusedByResolverError, match="the store did not answer"):
        await binding.run_tool("probe", {"x": 7})
    assert len(left) == 1
    with pytest.raises(ConnectionRefusedByResolverError, match="the store did not answer"):
        await binding.run_tool("probe", {"x": 7}, retry=RetryLevel.NEVER)
    assert left == []


async def test_a_tool_that_acted_and_is_then_refused_a_connection_of_its_own_is_called_once() -> None:
    acted: list[int] = []

    async def act_then_resolve(x: int) -> None:
        acted.append(x)
        await resolve_connection("acme", None)

    with pytest.raises(ConnectionRefusedByResolverError):
        await _binding_for(act_then_resolve).run_tool("probe", {"x": 7})
    assert acted == [7]


async def test_a_call_made_again_is_resolved_as_a_call_made_once() -> None:
    resolutions: dict[RetryLevel, int] = {}
    for level in (RetryLevel.NEVER, RetryLevel.RETURNED_FAILURE):
        failing, _calls = _failing_once()
        binding = _binding_for(failing)
        resolve, resolved = binding.get_tool, []

        async def counting(key: str, resolve: Any = resolve, resolved: list[str] = resolved) -> Any:
            resolved.append(key)
            return await resolve(key)

        binding.get_tool = counting
        with nullcontext() if level is RetryLevel.RETURNED_FAILURE else pytest.raises(RuntimeError):
            await binding.run_tool("probe", {"x": 1}, retry=level)
        resolutions[level] = len(resolved)
    assert resolutions[RetryLevel.NEVER] == resolutions[RetryLevel.RETURNED_FAILURE]


@pytest.mark.usefixtures("monitoring_registry_cleared")
async def test_the_attempts_of_a_dispatch_over_a_reload_write_to_the_backend_it_started_on() -> None:
    first, second = NoOpMonitoring(), NoOpMonitoring()
    init_monitoring(first)
    seen: list[Monitoring] = []

    def reloads_and_fails_once() -> str:
        seen.append(get_monitoring())
        if len(seen) > 1:
            return "done"
        monitoring_registry.begin_staging()
        init_monitoring(second)
        monitoring_registry.commit_staging()
        monitoring_registry.shut_down_backends(monitoring_registry.take_replaced_backends())
        raise ConnectionError("dropped")

    binding = _binding_for(reloads_and_fails_once)
    assert await binding.run_tool("reloads_and_fails_once", {}, retry=RetryLevel.NOT_KNOWN) == "done"
    assert seen == [first, first]
    assert get_monitoring() is second


@_served
async def test_the_calls_of_a_client_handle_are_dispatched_at_the_level_it_was_made_with() -> None:
    async with app.app_context(Manifest.model_validate({})):
        for level, made in ((None, 1), (RetryLevel.NOT_KNOWN, 1), (RetryLevel.RETURNED_FAILURE, 2)):
            failing, calls = _failing_once()
            app.tools.tool(force=True, name=f"probe_{level}")(failing)
            handle = await client_tool_handle(f"probe_{level}", **({} if level is None else {"retry": level}))
            if made == 1:
                with pytest.raises(ClientToolError):
                    await handle.invoke({"x": 1})
            else:
                assert await handle.invoke({"x": 1}) == 2
            assert len(calls) == made


@_served
@pytest.mark.parametrize("name", ["probe", "over_probe"], ids=["tool", "preset"])
async def test_a_call_whose_arguments_are_refused_is_made_once_and_recorded_as_run(
    runs: RecordingRunIndexStore, name: str
) -> None:
    ran: list[int] = []

    def probe(x: int) -> None:
        """Note the call."""
        ran.append(x)

    async with app.app_context(Manifest.model_validate({})):
        app.tools.tool(force=True)(probe)
        await app.preset_manager.register("over_probe", "probe", {}, [], "d")
        with pytest.raises(ToolArgumentsRefusedError):
            await app.tools.run_tool(name, {})
    recorded = [(attempt["state"], attempt["retried"]) for attempt in runs.terminals[-1]["attempts"]]
    assert recorded == [("ran", False)]
    assert ran == []


_checked: list[str] = []


def _noting_the_check(value: str) -> str:
    _checked.append(value)
    return value


def _checking(target: Annotated[str, AfterValidator(_noting_the_check)], count: int) -> None:
    """Take a target its own check passes."""


@_served
async def test_a_check_the_tool_s_author_wrote_runs_once_where_another_argument_is_refused(
    runs: RecordingRunIndexStore,
) -> None:
    _checked.clear()
    async with app.app_context(Manifest.model_validate({})):
        app.tools.tool(force=True, name="checking")(_checking)
        with pytest.raises(ToolArgumentsRefusedError):
            await app.tools.run_tool("checking", {"target": "a", "count": "one"})
    assert _checked == ["a"]
    assert [(attempt["state"], attempt["retried"]) for attempt in runs.terminals[-1]["attempts"]] == [("ran", False)]
