"""The model's tools: the reach of a call's ``tools``, its presets, their handles and what tools on demand lists.

The reach is computed once at the call's start by the one reach computation a session takes, an absent ``tools``
passed as the empty list. Each tool of the reach is bound by name as the kit adapter's handle whose call is the
tool's client-tool handle; a preset is a tool of its own name whose call runs its base tool through the base's
handle. A call that comes back as a pause is the reserved marker the pause's hook reads, keyed by the pause this run
records; a nested run's pause this run may not take over is the tool's error the model reads.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.tools import StructuredTool, ToolException
from tai42_contract.agent_kinds import BridgeTool, BridgeToolDefinition, RuntimeRefused
from tai42_contract.app import tai42_app
from tai42_contract.interactions import NestedParkOwnershipError, SuspendedInteraction
from tai42_contract.presets import PresetSpec
from tai42_contract.tools import ClientTool
from tai42_kit.interactions.park_adoption import resolve_park_adoption
from tai42_kit.interactions.park_marker import suspended_interaction_marker
from tai42_kit.llm.platform_tools import (
    ToolCall,
    current_tool_call_id,
    platform_tool_handle,
    preset_arguments_schema,
    preset_tool_handle,
)

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.composed_tools import literal_tool_names
from tai42_skeleton.operations.model_call.input import ToolsReach
from tai42_skeleton.operations.model_call.pause.drive import DriveQuestions
from tai42_skeleton.operations.model_call.pause.nested_dispatch import chained_tool_call
from tai42_skeleton.runs.nested_calls import engine_call
from tai42_skeleton.sessions.tool_reach import bound_tool_reach
from tai42_skeleton.tools.reach_search import rank_reach, tool_line

logger = logging.getLogger(__name__)


@dataclass
class ModelTools:
    """The handles a loop binds, the reach tools on demand lists, and the questions the calls stored."""

    handles: list[StructuredTool]
    entries: list[BridgeToolDefinition]
    pausable: bool
    questions: DriveQuestions

    @property
    def names(self) -> list[str]:
        """Every name the handles bind, as their caller named them."""
        return [handle.name for handle in self.handles]


class CallReach:
    """The reach tools on demand reads: the model call's tools and presets, each with its one line and schema."""

    def __init__(self, entries: Sequence[BridgeToolDefinition]) -> None:
        """Hold the reach's ``entries``."""
        self._entries = {entry.name: entry for entry in entries}

    async def list(self) -> Sequence[BridgeTool]:
        """Every tool of the reach as its name and one line."""
        return [BridgeTool(name=entry.name, description=entry.description) for entry in self._entries.values()]

    async def describe(self, name: str) -> BridgeToolDefinition:
        """One tool of the reach with its schema; a name outside it is refused."""
        entry = self._entries.get(name)
        if entry is None:
            raise RuntimeRefused(f"tool {name} is not in this model call's reach")
        return entry

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        """The reach's tools ranked by a match of ``query`` over their names and lines."""
        try:
            return rank_reach(await self.list(), query, max_results)
        except ValueError as exc:
            raise RuntimeRefused(str(exc)) from exc


def _taken_over(tool: str, result: Any, questions: DriveQuestions) -> Any:
    """``result`` as the tool message's value: a pause becomes the marker of the pause this run records."""
    if not isinstance(result, SuspendedInteraction):
        return result
    try:
        key, owner = resolve_park_adoption(
            result.resume_owner, interaction_id=result.interaction_id, tool_name=tool, expiry_at=result.expiry_at
        )
    except NestedParkOwnershipError as exc:
        raise ToolException(str(exc)) from exc
    if key == result.interaction_id:
        questions.note(result.interaction_ids)
    return suspended_interaction_marker(
        key,
        result.expiry_at,
        owner,
        interaction_ids=list(result.interaction_ids),
        caller_interaction_ids=list(result.caller_interaction_ids),
    )


def _client_call(clients: dict[str, ClientTool], questions: DriveQuestions) -> ToolCall:
    async def call(name: str, arguments: dict[str, Any]) -> Any:
        with chained_tool_call(), engine_call(current_tool_call_id()):
            # Taken over under the call's chain: a nested run's pause becomes this run's pause on the chain key.
            return _taken_over(name, await clients[name].invoke(arguments), questions)

    return call


async def _literal_names_known(tools: ToolsReach | None, presets: Sequence[PresetSpec]) -> None:
    """Refuse a literal name of ``tools`` or a preset's base tool that names no tool."""
    registered = await tai42_app.tools.get_tools()
    for name in [*(name for _, name in literal_tool_names(tools)), *(preset.base_tool for preset in presets)]:
        if name not in registered:
            raise BadRequestError(f"unknown tool {name}")


async def model_tools(tools: ToolsReach | None, presets: Sequence[PresetSpec]) -> ModelTools:
    """The handles and reach of a call's ``tools`` and ``presets`` for the identity bound now."""
    await _literal_names_known(tools, presets)
    reach = await bound_tool_reach(tools if tools is not None else [])
    bases = sorted({preset.base_tool for preset in presets} - set(reach))
    wanted = [*reach, *bases]
    clients = {handle.name: handle for handle in await tai42_app.tools.get_client_tools(wanted)} if wanted else {}
    questions = DriveQuestions()
    call = _client_call(clients, questions)
    handles: list[StructuredTool] = []
    entries: list[BridgeToolDefinition] = []
    for name in reach:
        client = clients[name]
        handles.append(platform_tool_handle(name, client.description, call))
        entries.append(
            BridgeToolDefinition(name=name, description=tool_line(client.description), schema=client.input_schema)
        )
    for preset in presets:
        handles.append(preset_tool_handle(preset, call))
        schema = preset_arguments_schema(preset, clients[preset.base_tool].input_schema)
        entries.append(BridgeToolDefinition(name=preset.name, description=tool_line(preset.description), schema=schema))
    pausable = False
    for name in [*reach, *(preset.base_tool for preset in presets)]:
        if await tai42_app.tools.pauses(name):
            pausable = True
            break
    return ModelTools(handles=handles, entries=entries, pausable=pausable, questions=questions)


__all__ = ["CallReach", "ModelTools", "model_tools"]
