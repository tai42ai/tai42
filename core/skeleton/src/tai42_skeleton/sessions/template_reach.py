"""A template's reach through the one check: its ownership record, a read or an act on it, a session's build sources."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplate, AgentTemplateOwnership
from tai42_contract.versioning.errors import DocumentNotFoundError

from tai42_skeleton.ownership import check_act, records_in_reach
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.storage.ownership import reached_file

#: The feature a sharee's role must read to reach a template shared with it.
AGENT_TEMPLATE_FEATURE = "agents"


async def stored_template_ownership(name: str) -> AgentTemplateOwnership:
    """Template ``name``'s ownership record; a name no template holds is out of reach."""
    try:
        return await agent_template_store().ownership(name)
    except DocumentNotFoundError as exc:
        raise RecordOutOfReachError(AGENT_TEMPLATE_KIND, name) from exc


async def reached_template(name: str, act: OwnershipAct) -> AgentTemplateOwnership:
    """Template ``name``'s ownership record once the one check lets the acting principal do ``act`` on it."""
    ownership = await stored_template_ownership(name)
    await check_act(ownership, act, name=name, feature=AGENT_TEMPLATE_FEATURE)
    return ownership


async def reached_build_sources(template: AgentTemplate) -> None:
    """Assert the acting principal may use ``template`` and each skill source its version names (the one check)."""
    await reached_template(template.name, OwnershipAct.USE)
    for skill in template.skills:
        await reached_file(skill.source, OwnershipAct.USE)


async def templates_in_reach(ownership: Sequence[tuple[str, AgentTemplateOwnership]]) -> set[str]:
    """The names among ``ownership``'s templates the acting principal reads in a list."""
    return {name for name, _ in await records_in_reach(ownership, feature=AGENT_TEMPLATE_FEATURE)}


__all__ = [
    "AGENT_TEMPLATE_FEATURE",
    "reached_build_sources",
    "reached_template",
    "stored_template_ownership",
    "templates_in_reach",
]
