"""The agent template as an owned kind: its reach, its owner's writes, the share act, its registration and its count.

A template's ownership record lives on its versioned document, one record for every version. A
create stamps the acting principal as the owner, private. Every read of one template is a read
act, every write the owner's; publishing is the share act.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager

from tai42_contract.ownership import OwnedKindRegistration, OwnershipAct, RecordOutOfReachError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplate, AgentTemplateOwnership
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.db import component_store_configured
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.operations import BadRequestError, operation
from tai42_skeleton.operations.limits import register_usage_count
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.sessions.template_store import agent_template_store
from tai42_skeleton.ownership import check_act, owned_write, records_in_reach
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


def template_owner_write(ownership: AgentTemplateOwnership) -> AbstractAsyncContextManager[str]:
    """The owner-standing read a store write of a template owned as ``ownership`` says is made under."""
    return owned_write(AGENT_TEMPLATE_KIND, ownership.owner)


async def templates_in_reach(ownership: Sequence[tuple[str, AgentTemplateOwnership]]) -> set[str]:
    """The names among ``ownership``'s templates the acting principal reads in a list."""
    return {name for name, _ in await records_in_reach(ownership, feature=AGENT_TEMPLATE_FEATURE)}


async def count_owned_templates(principal_ids: Sequence[str]) -> int:
    """How many templates ``principal_ids`` own, one per document whatever its versions.

    A deployment with no skeleton database stores no template.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        return 0
    return await agent_template_store().count_owned(principal_ids)


register_usage_count("max_agents", count_owned_templates)


async def _rewrite_ownership(name: str, ownership: AgentTemplateOwnership) -> None:
    try:
        await agent_template_store().set_ownership(name, ownership)
    except DocumentNotFoundError as exc:
        raise RecordOutOfReachError(AGENT_TEMPLATE_KIND, name) from exc


async def _all_ownership() -> list[tuple[str, AgentTemplateOwnership]]:
    return await agent_template_store().list_ownership()


def agent_template_registration() -> OwnedKindRegistration:
    """The template kind's ownership registration, over the template store's ownership records."""
    return whole_store_registration(
        AGENT_TEMPLATE_KIND,
        read_all=_all_ownership,
        rewrite=lambda name, _as_read, ownership: _rewrite_ownership(name, ownership),
    )


async def _share(name: str, share_with: ShareWith | None) -> SharedRecordView:
    async def write(ownership: AgentTemplateOwnership) -> None:
        await _rewrite_ownership(name, ownership)

    return await share_record(
        await stored_template_ownership(name), share_with, name=name, feature=AGENT_TEMPLATE_FEATURE, write=write
    )


@operation(
    summary="Share an agent",
    tags=["agents"],
    errors=[BadRequestError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_agent(name: str, share_with: ShareWith) -> SharedRecordView:
    """Publish the agent template ``name`` — every version — to the principals named, or to ``*``, its owner's act."""
    return await _share(name, share_with)


@operation(summary="Unshare an agent", tags=["agents"], errors=[*OWNER_ACT_ERRORS], response_model=SharedRecordView)
async def unshare_agent(name: str) -> SharedRecordView:
    """Return the agent template ``name`` to private, its owner's act."""
    return await _share(name, None)


__all__ = [
    "AGENT_TEMPLATE_FEATURE",
    "agent_template_registration",
    "count_owned_templates",
    "reached_build_sources",
    "reached_template",
    "share_agent",
    "stored_template_ownership",
    "template_owner_write",
    "templates_in_reach",
    "unshare_agent",
]
