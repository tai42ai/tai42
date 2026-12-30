"""A session's tool reach: its template's ``tools`` over the registered tools, as the tool gate's listing admits them.

The template's names, used with its owner's right, and trailing-``*`` patterns — absent, the deployment default — or
``all-readable`` (every name) select from the registered tools no declaration hides; the gate's one
listing answer (:func:`~tai42_skeleton.tools.dispatch_gate.tools_in_reach`) under the step's bound
identity keeps the ones that identity may call. The reach is computed at the open and at every turn's start, the
last set kept on the session's row, and the difference written as ``tools.changed {added, removed}``.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Sequence
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.sessions import AgentTemplate, TemplateTools, is_tool_pattern
from tai42_contract.tools import TOOL_META_HIDDEN
from tai42_kit.sessions import agent_template_defaults

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.operations.presets.taken_name import standing_holder
from tai42_skeleton.sessions.template_reach import named_tools, template_holding
from tai42_skeleton.sessions.writes import SessionWrite
from tai42_skeleton.tools.dispatch_gate import tools_in_reach
from tai42_skeleton.tools.held_names import HeldNames


def template_tools(tools: TemplateTools | None) -> TemplateTools:
    """A template's ``tools`` as it selects: its own, else the deployment default."""
    return tools if tools is not None else agent_template_defaults().default_tools


def selected_names(tools: TemplateTools | None, names: Iterable[str]) -> list[str]:
    """The names a template's ``tools`` selects among ``names``; ``None`` reads the deployment default."""
    patterns = template_tools(tools)
    if patterns == "all-readable":
        return sorted(names)
    return sorted(
        name
        for name in names
        if any(
            fnmatch.fnmatchcase(name, pattern) if is_tool_pattern(pattern) else name == pattern for pattern in patterns
        )
    )


async def bound_tool_reach(tools: TemplateTools | None, held: HeldNames | None = None) -> list[str]:
    """The sorted names of the reach ``tools`` gives the execution identity bound now.

    A name one of the records in flight holds, or one of ``held``'s where it is given, is used with that
    record's owner's right. A hidden tool is the platform's own to run, so no selection holds one, its exact
    name included.
    """
    registered = await tai42_app.tools.get_tools()
    offered = [name for name, tool in registered.items() if (tool.meta or {}).get(TOOL_META_HIDDEN) is not True]
    selected = selected_names(tools, offered)
    return sorted(await tools_in_reach(instance.app, selected, held))


async def template_tool_reach(template: AgentTemplate) -> list[str]:
    """The sorted names of the reach ``template`` gives the execution identity bound now.

    A tool it names is used with its owner's right; what a pattern, ``all-readable`` or an absent ``tools``
    selects is that identity's own. A template that is gone raises
    :class:`~tai42_contract.ownership.RecordOutOfReachError`.
    """
    held = HeldNames.of_template(template, await template_holding(template))
    return await bound_tool_reach(template.tools, held)


async def compute_tool_reach(template: AgentTemplate, identity: Any) -> list[str]:
    """The sorted names of the reach ``template`` gives ``identity`` (:func:`template_tool_reach`)."""
    with execution_identity_scope(identity):
        return await template_tool_reach(template)


async def deleted_tools(tools: TemplateTools | None) -> list[str]:
    """The tools ``tools`` names that are deleted: bound to nothing, and nothing stands under the name.

    A name something stands under that binds no tool now is not among them; the reach leaves both out.
    """
    binding = instance.app._tool_binding
    unbound = [name for name in named_tools(tools) if await binding.resolve_door_target(name) is None]
    return [name for name in unbound if await standing_holder(name) is None]


def reach_change(kept: Sequence[str] | None, reach: Sequence[str]) -> dict[str, list[str]] | None:
    """The ``tools.changed`` data between the kept reach and the new one; ``None`` where none was kept or none moved."""
    if kept is None:
        return None
    added = sorted(set(reach) - set(kept))
    removed = sorted(set(kept) - set(reach))
    if not added and not removed:
        return None
    return {"added": added, "removed": removed}


async def keep_tool_reach(write: SessionWrite, session_id: str, reach: list[str]) -> None:
    """Keep ``reach`` on the session's row in ``write``, its difference from the kept one a ``tools.changed``."""
    change = reach_change(await write.kept_tool_reach(session_id), reach)
    if change is not None:
        await write.append(session_id, 0, "tools.changed", change)
    await write.set(session_id, tool_reach=reach)


__all__ = [
    "bound_tool_reach",
    "compute_tool_reach",
    "deleted_tools",
    "keep_tool_reach",
    "reach_change",
    "selected_names",
    "template_tool_reach",
    "template_tools",
]
