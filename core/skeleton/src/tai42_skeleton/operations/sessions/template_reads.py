"""The agent-template family's reads: the one list, a template, its versions, and the defaults a template takes.

The one list is the template store's alone, the caller's reach: every read of one template is a
read act. A deployment with no skeleton database stores no template, so the list answers none.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.ownership import OwnershipAct
from tai42_contract.versioning.errors import DocumentNotFoundError, DocumentVersionNotFoundError
from tai42_contract.versioning.models import DocumentVersion
from tai42_kit.db import component_store_configured
from tai42_kit.sessions import agent_template_defaults

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.operations import BadRequestError, NotFoundError, NotSupportedError, operation
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.agent_templates import (
    AgentTemplateDefaults,
    AgentTemplateListing,
    AgentTemplateVersionList,
    AgentTemplateVersionView,
    AgentTemplateView,
)
from tai42_skeleton.operations.sessions.default_agent_file import DEFAULT_AGENT_INSTRUCTIONS
from tai42_skeleton.operations.sessions.template_ownership import reached_template, templates_in_reach
from tai42_skeleton.operations.sessions.template_store import (
    agent_template_store,
    stored_template_body,
    template_ownership_of,
)
from tai42_skeleton.operations.versioning_gate import require_versioned_store

_OWNERSHIP_FIELDS = {"owner", "visibility", "shared_with", "enabled"}


async def template_view(name: str) -> dict[str, Any]:
    """Template ``name``'s active version with its ownership fields; a name no template holds is a 404."""
    store = agent_template_store()
    try:
        record = await store.get(name)
        version, body = await store.active(name)
    except DocumentNotFoundError as exc:
        raise NotFoundError(f"agent {name} does not exist") from exc
    ownership = template_ownership_of(record).model_dump(exclude={"runs_as", "runs_as_fingerprint"})
    return {"name": name, "version": version, **body.model_dump(), **ownership}


@operation(summary="List the agents", tags=["agents"], response_model=AgentTemplateListing)
async def list_agents() -> dict[str, Any]:
    """The agent templates in the caller's reach, each with its kind, newest version and ownership fields."""
    if not component_store_configured(SKELETON_COMPONENT):
        return {"items": [], "total": 0}
    store = agent_template_store()
    newest = await store.list_newest()
    ownership = await store.list_ownership()
    reached = await templates_in_reach(ownership)
    items = [
        {
            "name": name,
            "kind": newest[name][1].kind,
            "version": newest[name][0],
            **record.model_dump(include=_OWNERSHIP_FIELDS),
        }
        for name, record in ownership
        if name in reached and name in newest
    ]
    return {"items": items, "total": len(items)}


@operation(
    summary="Get an agent",
    tags=["agents"],
    errors=[NotFoundError, NotSupportedError, *USE_ERRORS],
    response_model=AgentTemplateView,
)
async def get_agent(name: str) -> dict[str, Any]:
    """The agent template ``name``'s active version, its fields and its ownership fields."""
    require_versioned_store()
    await reached_template(name, OwnershipAct.READ)
    return await template_view(name)


def version_number(version: str) -> int:
    """A version path segment as its number; one that is no integer is a 400."""
    try:
        return int(version)
    except ValueError as exc:
        raise BadRequestError("version must be an integer") from exc


def _version_view(raw_version: DocumentVersion) -> dict[str, Any]:
    return {
        "version": raw_version.version,
        "body": stored_template_body(raw_version.body),
        "tags": list(raw_version.tags),
        "created_at": raw_version.created_at,
        "is_current": raw_version.is_current,
    }


@operation(
    summary="List an agent's versions",
    tags=["agents"],
    errors=[NotFoundError, NotSupportedError, *USE_ERRORS],
    response_model=AgentTemplateVersionList,
)
async def list_agent_versions(name: str) -> list[dict[str, Any]]:
    """Every version of the agent template ``name``, the active one marked."""
    require_versioned_store()
    await reached_template(name, OwnershipAct.READ)
    try:
        versions = await agent_template_store().versions(name)
    except DocumentNotFoundError as exc:
        raise NotFoundError(f"agent {name} does not exist") from exc
    return [_version_view(version) for version in versions]


@operation(
    summary="Get a version of an agent",
    tags=["agents"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, *USE_ERRORS],
    response_model=AgentTemplateVersionView,
)
async def get_agent_version(name: str, version: str) -> dict[str, Any]:
    """One version of the agent template ``name``."""
    number = version_number(version)
    require_versioned_store()
    await reached_template(name, OwnershipAct.READ)
    try:
        return _version_view(await agent_template_store().version(name, number))
    except DocumentVersionNotFoundError as exc:
        raise NotFoundError(f"agent {name} has no version {number}") from exc


@operation(summary="Get the defaults an agent takes", tags=["agents"], response_model=AgentTemplateDefaults)
async def get_agent_defaults() -> dict[str, Any]:
    """The deployment's default tools a template without ``tools`` takes, and the default agent file's text."""
    return {"tools": agent_template_defaults().default_tools, "instructions": DEFAULT_AGENT_INSTRUCTIONS}


__all__ = [
    "get_agent",
    "get_agent_defaults",
    "get_agent_version",
    "list_agent_versions",
    "list_agents",
    "template_view",
    "version_number",
]
