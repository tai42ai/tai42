"""Base tools for the runs-index chokepoint integration test.

A ``leaf`` plain tool and a ``redispatch`` tool whose body re-enters ``run_tool`` on
another registered preset — the nested-dispatch shape the runs-index outermost guard
is proven against. Kept in its own module so no single module is imported by two
manifest sections (the preset-engine convention).
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.monitoring import TokenUsage
from tai42_contract.tools import report_dispatch_usage
from tai42_kit.interactions.park_index import DriveInProgressError


@tai42_app.tools.tool
def leaf(city: str) -> dict:
    """A plain leaf tool a preset can bake over."""
    return {"city": city}


@tai42_app.tools.tool
async def redispatch(target: str) -> Any:
    """Dispatch another registered preset by name from inside a tool body — the nested
    ``run_tool`` re-entry an OUTER preset drives an INNER preset through."""
    return await tai42_app.tools.run_tool(target, {})


@tai42_app.tools.tool
async def read_run() -> dict:
    """The run id the state context names inside this dispatch, and inside a nested one."""
    from tai42_kit.utils.state_context import current_state_context

    own = current_state_context()
    nested = await tai42_app.tools.run_tool("nested_read_run", {})
    return {"own": own.run if own is not None else None, "nested": nested["own"]}


@tai42_app.tools.tool
async def nested_read_run() -> dict:
    """The run id the state context names inside this (nested) dispatch."""
    from tai42_kit.utils.state_context import current_state_context

    own = current_state_context()
    return {"own": own.run if own is not None else None}


@tai42_app.tools.tool
def report_usage(input_tokens: int, output_tokens: int, cost_usd: float | None = None) -> str:
    """Report one model call's usage to the open dispatch."""
    report_dispatch_usage(TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost_usd))
    return "reported"


@tai42_app.tools.tool
async def report_usage_and_redispatch() -> str:
    """Report usage, then dispatch ``report_usage`` nested, which reports its own."""
    report_dispatch_usage(TokenUsage(input_tokens=10, output_tokens=4))
    return await tai42_app.tools.run_tool("report_usage", {"input_tokens": 5, "output_tokens": 2, "cost_usd": 0.25})


@tai42_app.tools.tool
async def resume_a_live_drive_turns_away(interaction_id: str, ask_result: dict, answered_by: str) -> None:
    """A continuation tool whose step another worker drives."""
    raise DriveInProgressError("thread-1", interaction_id)


@tai42_app.tools.tool
async def read_run_as_reaction(interaction_id: str, event: dict, values: dict) -> dict:
    """A form reaction handler that answers the run id its state context names."""
    from tai42_kit.utils.state_context import current_state_context

    own = current_state_context()
    return {"own": own.run if own is not None else None}


async def react_as_a_parked_run() -> dict:
    """Run the reaction handler ``read_run_as_reaction`` in the frame of a park that captured run ``parked-run``."""
    from tai42_contract.states import StateContext

    from tai42_skeleton.interactions.reaction import _run_reaction

    return await _run_reaction(
        reaction_tool="read_run_as_reaction",
        identity="parker",
        fingerprint=None,
        state_ctx=StateContext(door="api:tools", candidates=None, thread=None, run="parked-run"),
        asked_by=[],
        record_frames=(),
        interaction_id="i-1",
        event={},
        values={},
        deadline=5.0,
    )


@tai42_app.tools.tool
async def react_inside_this_dispatch() -> dict:
    """Run a parked run's reaction handler nested inside this dispatch."""
    return await react_as_a_parked_run()
