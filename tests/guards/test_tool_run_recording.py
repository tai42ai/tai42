"""Every tool call runs through ``ToolBinding.run_tool``, which writes the run's record."""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.instances import Instances, library_classes
from _whole_repo_checks.live_doors import backend_jobs
from _whole_repo_checks.served_apps import server_classes
from _whole_repo_checks.source_calls import SourceCall, names_used, product_calls, product_modules, source_calls

ROOT = Path(__file__).resolve().parents[2]

# The tool classes of FastMCP, and the two members that run one.
_TOOL_CLASSES = {"FunctionTool", "Tool", "TransformedTool"}
_LIBRARIES = {"fastmcp", "mcp"}
_RUNS_A_TOOL = {"fn", "run"}
# The seam's own function that makes the call running a tool.
_BODY = "in_process_body"
_SEAM = "tai42_skeleton.tools.binding."
_JOB_BODIES = {
    "tai42_kit.backend.job_run.run_dispatched_tool",
    "tai42_kit.backend.callback.callback_execution",
}


def _records_tool_calls(server: SourceCall) -> bool:
    """Whether the function that makes the MCP server gives it the middleware that calls the seam."""
    return any(
        call.scope is server.scope
        and call.name == "add_middleware"
        and "McpToolEdgeMiddleware" in names_used(call.module, call.node.args)
        for call in source_calls([server.module])
    )


def test_every_tool_call_in_the_app_goes_through_the_seam() -> None:
    calls = product_calls(ROOT)
    modules = product_modules(ROOT)
    tools = Instances(modules, library_classes(modules, _TOOL_CLASSES, _LIBRARIES))
    runs = [call for call in calls if call.name == _BODY or tools.called_on(call, _RUNS_A_TOOL)]
    server_kinds = server_classes(ROOT)
    servers = [call for call in calls if server_kinds.made_by(call)]
    assert any(run.door.startswith(_SEAM) for run in runs)
    assert servers
    unguarded = [
        DoorBehaviour.TOOL_CALL_SEAM.unguarded(run.door, run.place, "runs a tool outside the run_tool seam")
        for run in runs
        if not run.door.startswith(_SEAM)
    ]
    unguarded += [
        DoorBehaviour.TOOL_CALL_SEAM.unguarded(
            server.door, server.place, "makes an MCP server without McpToolEdgeMiddleware"
        )
        for server in servers
        if not _records_tool_calls(server)
    ]
    report = door_report(ROOT, DoorBehaviour.TOOL_CALL_SEAM, unguarded)
    assert not report, report


def test_every_backend_job_goes_through_the_seam() -> None:
    unguarded = [
        DoorBehaviour.BACKEND_JOB_SEAM.unguarded(
            job.name,
            job.place,
            "the source does not say which function this job runs"
            if job.reaches is None
            else "a backend job that runs no dispatched tool",
        )
        for job in backend_jobs(ROOT)
        if job.reaches is None or not job.reaches & _JOB_BODIES
    ]
    report = door_report(ROOT, DoorBehaviour.BACKEND_JOB_SEAM, unguarded)
    assert not report, report
