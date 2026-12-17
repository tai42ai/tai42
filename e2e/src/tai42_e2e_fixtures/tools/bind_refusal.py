"""The bind-refusing probe: a tool that owns a conversation target-bind validator and names a composed call.

A route whose target resolves to the probe is refused while the preset it targets bakes ``refuse_bind``;
a preset over the probe whose ``tool`` names another preset composes that preset.
"""

from __future__ import annotations

from typing import Annotated, Any

from tai42_contract.app import tai42_app
from tai42_contract.conversations import ApiConversationRouteCreate, ChannelConversationRouteCreate
from tai42_contract.presets import PresetBody
from tai42_contract.tools import ToolKwargsOf

_BIND_REFUSAL_PROBE = "e2e_bind_refusal_probe"


def _bind_refusal_line(preset: str) -> str:
    """The line the probe's validator refuses a route over ``preset`` with."""
    return f"preset {preset!r} bakes refuse_bind, which {_BIND_REFUSAL_PROBE} refuses to bind"


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_bind_refusal_probe(
    refuse_bind: bool = False,
    tool: str | None = None,
    tool_kwargs: Annotated[dict[str, Any] | None, ToolKwargsOf("tool")] = None,
) -> object:
    """Run ``tool`` with ``tool_kwargs`` when a tool is named; else report ``refuse_bind``."""
    if tool is None:
        return {"refuse_bind": refuse_bind}
    return await tai42_app.tools.run_tool(tool, tool_kwargs or {})


async def _refuse_a_baked_bind(
    create: ApiConversationRouteCreate | ChannelConversationRouteCreate, candidate_body: PresetBody | None
) -> list[str]:
    if candidate_body is None or not candidate_body.fixed_kwargs.get("refuse_bind"):
        return []
    return [_bind_refusal_line(create.target_name)]


tai42_app.conversations.register_target_validator("tool", _BIND_REFUSAL_PROBE, _refuse_a_baked_bind)
