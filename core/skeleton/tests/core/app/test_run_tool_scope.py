"""``ToolBinding.run_tool`` is pure dispatch — it opens NO span. Tool spans
are owned by a consumer's interrupt-resume seam and the agent callbacks; a plain
``run_tool`` (standalone / hook / worker) is untraced unless a tool opts into
the ``:monitor`` extension.

This drives the real validate/call/extract path (no mocked adapter) so tool-body
extraction is genuinely exercised, against a mock monitoring backend whose writer
records calls installed through the process registry — proving dispatch touches
neither ``start_span`` nor ``record_span``.
"""

import asyncio
from unittest.mock import MagicMock

import pytest
from fastmcp.tools.function_tool import FunctionTool
from tai42_contract.tools import TOOL_META_TURN_TIMEOUT_SECONDS
from tai42_kit.utils.run_bound import run_bound

from tai42_skeleton.app import server as server_module
from tai42_skeleton.monitoring import get_monitoring, init_monitoring, reset_monitoring
from tai42_skeleton.tools.binding import ToolBinding
from tai42_skeleton.tools.retry import ToolRetryRegistry

from ..._fakes.async_returning import async_returning
from ..._fakes.function_tool import function_tool_running

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform", "process_app_bound")


@pytest.fixture
def recording_monitoring():
    """Install a mock monitoring backend whose writer records calls for the
    duration of the test, then reset so it cannot leak into the next test."""
    writer = MagicMock()
    monitoring = MagicMock()
    monitoring.writer = writer
    init_monitoring(monitoring)
    try:
        yield writer
    finally:
        reset_monitoring()


def _binding_of(tool: FunctionTool) -> ToolBinding:
    """A binding whose every name is ``tool``, over an app that is not the process's bound one."""
    app_mock = MagicMock(spec=server_module.TaiMCP)
    # A tool of an item that names no connector: no connection is resolved for it.
    app_mock._manifest.connector_of_module.return_value = None
    # A mock app answers every property with a Mock; the dispatch seam must
    # see a REAL empty retry registry (no declarations), never a Mock "policy".
    app_mock._tool_retry_registry = ToolRetryRegistry()
    app_mock.preset_manager.is_registered.return_value = False  # a plain tool key, never a registered preset
    binding = ToolBinding(app_mock)
    app_mock._tool_binding = binding
    binding.get_tool = async_returning(tool)
    return binding


class TestRunToolMonitoring:
    def test_run_tool_extracts_body_result_without_opening_a_span(self, recording_monitoring):
        writer = recording_monitoring

        def my_tool(x: int) -> dict:
            """Echo + double the input."""
            # Returns a value distinct from any echo of the raw arguments, so the
            # assertion proves the tool body actually ran and its result was
            # extracted (not merely the input passed through).
            return {"echoed": x, "doubled": x * 2}

        binding = _binding_of(function_tool_running(my_tool))

        result = asyncio.run(binding.run_tool("my_tool", {"x": 5}))

        # The real adapter validated {"x": 5}, drove the body, and the body's
        # value was extracted + json-normalized.
        assert result == {"echoed": 5, "doubled": 10}

        # The recording backend the code would reach IF it traced was installed,
        # yet dispatch opened no span.
        assert get_monitoring().writer is writer
        writer.start_span.assert_not_called()
        writer.record_span.assert_not_called()


def test_run_tool_resolves_fastmcp_context_injection():
    # A tool with a fastmcp ``Context`` param: FastMCP transforms it into a
    # ``Depends(get_context)`` injection at registration. run_tool must invoke the
    # injected-param WRAPPER (which resolves the current Context), not the raw fn
    # — the raw fn would receive the Depends sentinel as ``ctx`` (or raise).
    from fastmcp import Context, FastMCP
    from fastmcp.server.context import set_context

    async def ctx_tool(x: int, ctx: Context) -> str:
        # Return ctx's concrete type so an injected real Context is observable.
        return f"x={x}|ctx={type(ctx).__name__}"

    binding = _binding_of(FunctionTool.from_function(ctx_tool))

    server = FastMCP("ctx-test")

    async def run():
        with set_context(Context(fastmcp=server)):
            return await binding.run_tool("ctx_tool", {"x": 5})

    assert asyncio.run(run()) == "x=5|ctx=Context"


async def test_a_dispatch_runs_under_the_turn_timeout_its_own_bindings_tool_declares():
    async def bounded_probe() -> float | None:
        bound = run_bound()
        return None if bound is None else bound.seconds

    tool = FunctionTool.from_function(bounded_probe, meta={TOOL_META_TURN_TIMEOUT_SECONDS: 45})

    assert await _binding_of(tool).run_tool("bounded_probe", {}) == 45
