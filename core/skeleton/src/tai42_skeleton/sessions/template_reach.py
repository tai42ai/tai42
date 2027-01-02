"""A template's reach through the one check: its ownership record, an act on it by a principal, its build sources."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    AgentTemplate,
    AgentTemplateOwnership,
    TemplateTools,
    is_tool_pattern,
)
from tai42_contract.versioning.errors import DocumentNotFoundError

from tai42_skeleton.interactions.asker_context import current_session_asker
from tai42_skeleton.ownership.check import check_act, check_principal_act, records_in_reach
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_folders import pinned_folders
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.storage.ownership import reached_files_of
from tai42_skeleton.tools.held_names import HoldingRecord, with_origins


async def stored_template_ownership(name: str) -> AgentTemplateOwnership:
    """Template ``name``'s ownership record; a name no template holds is out of reach."""
    try:
        return await agent_template_store().ownership(name)
    except DocumentNotFoundError as exc:
        raise RecordOutOfReachError(AGENT_TEMPLATE_KIND, name) from exc


async def reached_template(name: str, act: OwnershipAct) -> AgentTemplateOwnership:
    """Template ``name``'s ownership record once the one check lets the acting principal do ``act`` on it."""
    ownership = await stored_template_ownership(name)
    await check_act(ownership, act, name=name)
    return ownership


async def template_reached_by(principal: str, name: str, act: OwnershipAct) -> AgentTemplateOwnership:
    """Template ``name``'s ownership record once the one check lets ``principal`` do ``act`` on it."""
    ownership = await stored_template_ownership(name)
    await check_principal_act(principal, ownership, act, name=name)
    return ownership


@dataclass(frozen=True, slots=True)
class BuildSources:
    """The files a version of an agent pins and the agent's owner, whose right they are read with."""

    owner: str
    files: list[str]


async def reached_build_sources(template: AgentTemplate) -> BuildSources:
    """Assert the acting principal may use ``template``, and its owner each file its stored folders pin.

    Answers the files with that owner.
    """
    ownership = await reached_template(template.name, OwnershipAct.USE)
    folders = pinned_folders(template.name, template.version, template)
    pinned = [resource_id for _folder, files in folders for resource_id in files]
    await reached_files_of(ownership.owner, pinned, OwnershipAct.USE)
    return BuildSources(owner=ownership.owner, files=pinned)


def named_tools(tools: TemplateTools | None) -> list[str]:
    """The entries of ``tools`` that are tool names, which the template holds; a pattern, or none given, holds none."""
    if tools is None or tools == "all-readable":
        return []
    return [entry for entry in tools if not is_tool_pattern(entry)]


def _holding(ownership: AgentTemplateOwnership, tools: TemplateTools | None) -> HoldingRecord:
    return HoldingRecord(ownership, with_origins(named_tools(tools)))


async def template_holding(template: AgentTemplate) -> HoldingRecord:
    """The tool names the version ``template`` holds, under its record as it stands; a deleted one is out of reach."""
    return _holding(await stored_template_ownership(template.name), template.tools)


async def template_in_flight(name: str) -> HoldingRecord | None:
    """The tool names template ``name`` holds in the dispatches in flight, ``None`` where the template is gone.

    Inside a session of it they are those of the version the session is pinned to, else of the active one.
    """
    try:
        ownership = await agent_template_store().ownership(name)
        asker = current_session_asker()
        session = None if asker is None else await read_record(asker.session_id)
        if session is not None and session.agent == name:
            return _holding(ownership, (await template_at(name, session.agent_version)).tools)
        _version, body = await agent_template_store().active(name)
    except DocumentNotFoundError:
        return None
    return _holding(ownership, body.tools)


async def templates_in_reach(ownership: Sequence[tuple[str, AgentTemplateOwnership]]) -> set[str]:
    """The names among ``ownership``'s templates the acting principal reads in a list."""
    return {name for name, _ in await records_in_reach(ownership)}


__all__ = [
    "BuildSources",
    "named_tools",
    "reached_build_sources",
    "reached_template",
    "stored_template_ownership",
    "template_holding",
    "template_in_flight",
    "template_reached_by",
    "templates_in_reach",
]
