"""A session's tool reach: its template's ``tools`` over the registered tools, as the tool gate's listing admits them.

The template's names and trailing-``*`` patterns — absent, the deployment default — or
``all-readable`` (every name) select from the registered tools; the gate's one listing answer
(:func:`~tai42_skeleton.tools.dispatch_gate.tools_in_reach`) under the step's bound identity keeps
the ones that identity may call. The reach is computed at the open and at every turn's start, the
last set kept on the session's row, and the difference written as ``tools.changed {added, removed}``.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Sequence
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.sessions import TemplateTools
from tai42_kit.sessions import agent_template_defaults

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.sessions.writes import SessionWrite
from tai42_skeleton.tools.dispatch_gate import tools_in_reach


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
        if any(fnmatch.fnmatchcase(name, pattern) if pattern.endswith("*") else name == pattern for pattern in patterns)
    )


async def bound_tool_reach(tools: TemplateTools | None) -> list[str]:
    """The sorted names of the reach a template's ``tools`` gives the execution identity bound now."""
    selected = selected_names(tools, await tai42_app.tools.get_tools())
    return sorted(await tools_in_reach(instance.app, selected))


async def compute_tool_reach(tools: TemplateTools | None, identity: Any) -> list[str]:
    """The sorted names of the reach a template's ``tools`` gives ``identity``."""
    with execution_identity_scope(identity):
        return await bound_tool_reach(tools)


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
    "keep_tool_reach",
    "reach_change",
    "selected_names",
    "template_tools",
]
