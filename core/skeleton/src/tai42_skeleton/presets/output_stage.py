"""A preset's output stage applied where fastmcp runs the preset, at the MCP edge.

A preset call that returns runs its output stage on the result here. One whose base parks never
sees its real result: its frame (:mod:`tai42_skeleton.tools.stage_frames`) is captured when the
park is raised, and the stage is applied where that result reappears after the resume.
"""

from __future__ import annotations

from fastmcp.tools.base import ToolResult
from tai42_contract.presets import PresetOutputStage
from tai42_kit.interactions.park_marker import carries_park_marker

from tai42_skeleton.tools.run_value import _tool_result_value
from tai42_skeleton.tools.secret_reveal import secret_was_revealed
from tai42_skeleton.tools.tool_errors import staged_value


def _is_park(result: ToolResult) -> bool:
    """Whether a preset's forwarded ``result`` carries a park's reserved marker rather than the tool's output."""
    return carries_park_marker(result.structured_content)


async def apply_output_stage_live(stage: PresetOutputStage, result: ToolResult) -> ToolResult:
    """Run ``stage`` over a preset's forwarded ``result`` and return what the preset answers.

    A park and an error result pass through untouched. Otherwise the stage runs on the value an
    in-process caller receives; with an output map the mapped value is returned as a new result (an
    object as structured content, any other JSON value in the wrap form). A refusal raises the tool
    error of the stage's words.
    """
    if _is_park(result) or result.is_error:
        return result
    mapped = await staged_value(stage, _tool_result_value(result), carries_secret=secret_was_revealed())
    if stage.output_map is None:
        return result
    if isinstance(mapped, dict):
        return ToolResult(structured_content=mapped)
    return ToolResult(content=mapped, structured_content={"result": mapped}, meta={"fastmcp": {"wrap_result": True}})
