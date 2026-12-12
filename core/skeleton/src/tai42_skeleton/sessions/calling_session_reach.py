"""A child a session's turn makes stays within the calling session's tool reach.

A run that is a session's turn — the bridge's dispatch and every dispatch nested in it — creates or
versions a template, opens or forks a session, or moves one to another version only where the
child's reach is a subset of the calling session's: both resolved now under the run's bound
identity, ``all-readable`` in the child only where the calling session's is ``all-readable``. A run
that is no session is not checked here.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.sessions import AgentTemplate, TemplateTools

from tai42_skeleton.interactions.session_ask import current_session_asker
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.tool_reach import bound_tool_reach, template_tools


@dataclass(frozen=True)
class _Beyond:
    """What a child reaches beyond the calling session: a tool, or ``all-readable`` where ``tool`` is ``None``."""

    tool: str | None


async def _calling_session_tools(session_id: str) -> TemplateTools:
    record = await read_record(session_id)
    if record is None:
        raise LookupError(f"the calling session {session_id} holds no record")
    return template_tools((await template_at(record.agent, record.agent_version)).tools)


async def _beyond_calling_session(tools: TemplateTools | None) -> _Beyond | None:
    asker = current_session_asker()
    if asker is None:
        return None
    calling = await _calling_session_tools(asker.session_id)
    if calling == "all-readable":
        return None
    child = template_tools(tools)
    if child == "all-readable":
        return _Beyond(tool=None)
    outside = sorted(set(await bound_tool_reach(child)) - set(await bound_tool_reach(calling)))
    return _Beyond(tool=outside[0]) if outside else None


async def tools_refusal(tools: TemplateTools | None) -> str | None:
    """Why a template whose ``tools`` reach beyond the calling session's is refused; ``None`` where it is not."""
    beyond = await _beyond_calling_session(tools)
    if beyond is None:
        return None
    if beyond.tool is None:
        return "all-readable is wider than the calling session's reach"
    return f"tool {beyond.tool} is not in the calling session's reach"


async def template_refusal(template: AgentTemplate) -> str | None:
    """Why a session of ``template`` that reaches beyond the calling session's is refused; ``None`` where it is not."""
    beyond = await _beyond_calling_session(template.tools)
    if beyond is None:
        return None
    if beyond.tool is None:
        return f"agent {template.name} reaches all-readable, wider than the calling session's reach"
    return f"agent {template.name} reaches tool {beyond.tool}, which is not in the calling session's reach"


__all__ = ["template_refusal", "tools_refusal"]
