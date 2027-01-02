"""The agent template as an owned kind: its owner's writes, the share act, its registration and its count.

A template's ownership record lives on its versioned document, one record for every version. A
create stamps the acting principal as the owner, private. Every read of one template is a read
act, every write the owner's; publishing is the share act.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Sequence
from contextlib import AbstractAsyncContextManager, suppress

from tai42_contract.ownership import OwnedKindRegistration, OwnershipAct, RecordOutOfReachError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplateOwnership
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.db import component_store_configured
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.limits.usage import register_usage_count
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.sessions.template_reach import stored_template_ownership
from tai42_skeleton.sessions.template_store import agent_template_store


def template_owner_write(name: str, act: OwnershipAct) -> AbstractAsyncContextManager[AgentTemplateOwnership]:
    """The owner's ``act`` on template ``name``: its record read, decided and written under the record's lock."""
    return owners_write(AGENT_TEMPLATE_KIND, name, act, read=lambda: stored_template_ownership(name))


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


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each template of ``names`` that is ``owner``'s, one with open sessions too; answer the names gone.

    Its version history is kept.
    """
    leaving = records_to_remove(owner, names, await _all_ownership())
    for name, ownership in leaving.items():
        if ownership is not None:
            # One deleted since the read is gone, as the removal leaves it.
            with suppress(DocumentNotFoundError):
                await agent_template_store().soft_delete(name)
    return list(leaving)


async def _ownership_named(names: Collection[str]) -> list[tuple[str, AgentTemplateOwnership]]:
    return await agent_template_store().ownership_named(names)


def agent_template_registration() -> OwnedKindRegistration:
    """The template kind's ownership registration, over the template store's ownership records.

    The records of given names are read by name: every fire at an agent reads its template so.
    """
    registration = whole_store_registration(
        AGENT_TEMPLATE_KIND,
        read_all=_all_ownership,
        rewrite=lambda name, _as_read, ownership: _rewrite_ownership(name, ownership),
        remove_with_owner=_remove_with_owner,
        share_route="/api/agents/{name}/share",
    )
    return dataclasses.replace(registration, records_named=_ownership_named)


async def _share(name: str, share_with: ShareWith | None) -> SharedRecordView:
    async def write(ownership: AgentTemplateOwnership) -> None:
        await _rewrite_ownership(name, ownership)

    return await share_record(
        AGENT_TEMPLATE_KIND,
        name,
        share_with,
        read=lambda: stored_template_ownership(name),
        write=write,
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
    "agent_template_registration",
    "count_owned_templates",
    "share_agent",
    "template_owner_write",
    "unshare_agent",
]
