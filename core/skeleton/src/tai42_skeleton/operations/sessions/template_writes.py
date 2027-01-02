"""The agent-template family's writes: create, a new version, rollback, rename, delete, tags, and validate.

A create, a new version and a validate share the template's refusals, and a rollback refuses the
environment of the version it makes active as they do; a create and a new version store the body
with its stored folders pinned; a create is also counted against its owner's templates limit, the
count and the insert under the person's lock. Every write but the create is the owner's act, made
under the record's lock.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final

from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import OwnershipAct, OwnerUnboundError
from tai42_contract.presets import PRESET_NAME_PATTERN
from tai42_contract.retry import RetryLevel, ToolRetry
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    AgentTemplateBody,
    AgentTemplateOwnership,
    StoredFolder,
    TemplateEnvironment,
    TemplateTools,
)
from tai42_contract.versioning.errors import DocumentExistsError, DocumentNotFoundError, DocumentVersionNotFoundError

from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    LimitReachedError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.limits.count_lock import person_count_lock
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.ownership_acts import OWNER_ACT_ERRORS
from tai42_skeleton.operations.response_models.agent_templates import (
    AgentTemplateDeleted,
    AgentTemplateValidation,
    AgentTemplateVersionTags,
    AgentTemplateView,
)
from tai42_skeleton.operations.sessions.template_ownership import count_owned_templates, template_owner_write
from tai42_skeleton.operations.sessions.template_reads import template_view, version_number
from tai42_skeleton.operations.sessions.template_requests import (
    AgentTemplateCreate,
    AgentTemplateRename,
    AgentTemplateRollback,
    AgentTemplateTags,
)
from tai42_skeleton.operations.sessions.template_validation import (
    checked_template,
    refuse_environment_beyond_acting_reach,
)
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.ownership.standing import owned_create
from tai42_skeleton.sessions.agent_sessions_lock import agent_sessions_lock
from tai42_skeleton.sessions.calling_session_reach import tools_refusal
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.store import count_open_sessions_of_agent
from tai42_skeleton.sessions.template_reach import reached_template
from tai42_skeleton.sessions.template_store import agent_template_store

_TEMPLATE_WRITE_ERRORS = (BadRequestError, NotFoundError, NotSupportedError, ValidationRejectedError, *OWNER_ACT_ERRORS)

_TEMPLATE_NAME_RE: Final = re.compile(PRESET_NAME_PATTERN)


def _refuse_name(name: str, field: str) -> None:
    """Refuse ``name`` outside the template name rule, naming the body member ``field`` it came in."""
    if _TEMPLATE_NAME_RE.fullmatch(name) is None:
        raise BadRequestError(f"invalid agent name {name!r}: must match {PRESET_NAME_PATTERN}", extra={"field": field})


@asynccontextmanager
async def _template_without_open_sessions(name: str) -> AsyncIterator[None]:
    """Run the body under template ``name``'s sessions lock, refused while the template has an open session."""
    async with agent_sessions_lock(name):
        open_sessions = await count_open_sessions_of_agent(name)
        if open_sessions:
            raise ConflictError(f"agent {name} has {open_sessions} open sessions")
        yield


def _body(
    kind: str,
    instructions: str,
    environment: TemplateEnvironment | None,
    skills: list[StoredFolder] | None,
    kind_folders: list[StoredFolder] | None,
    tools: TemplateTools | None,
    sandbox_profile: str | None,
    keep_running: bool,
    retention_seconds: int | None,
    kind_settings: dict[str, Any] | None,
    retry: RetryLevel,
    conversions: list[ConversionLine] | None,
) -> AgentTemplateBody:
    """The template body a write's fields give; one the model refuses is a 422 naming the fields."""
    return validate_body(
        AgentTemplateBody,
        {
            "kind": kind,
            "instructions": instructions,
            "environment": environment if environment is not None else {},
            "skills": skills if skills is not None else [],
            "kind_folders": kind_folders if kind_folders is not None else [],
            "tools": tools,
            "sandbox_profile": sandbox_profile,
            "keep_running": keep_running,
            "retention_seconds": retention_seconds,
            "kind_settings": kind_settings if kind_settings is not None else {},
            "retry": retry,
            "conversions": conversions if conversions is not None else [],
        },
        "agent",
        error=ValidationRejectedError,
    )


async def _refuse_beyond_calling_session(body: AgentTemplateBody) -> None:
    """Refuse a template whose ``tools`` reach beyond the calling session's, from a session's turn."""
    refusal = await tools_refusal(body.tools)
    if refusal is not None:
        raise BadRequestError(refusal)


async def _create_counted(name: str, body: AgentTemplateBody, owner: str) -> None:
    """Write ``owner``'s template ``name`` once the person's templates limit admits one more."""
    limits = await effective_limits(owner)
    async with person_count_lock(limits.person):
        used = await count_owned_templates(limits.person.principal_ids)
        limit = limits.values.max_agents
        if used >= limit:
            raise LimitReachedError(f"you have {used} agents; the limit is {limit}.")
        try:
            await agent_template_store().create(name, body, AgentTemplateOwnership(owner=owner))
        except DocumentExistsError as exc:
            raise ConflictError(f"agent {name} already exists", extra={"field": "name"}) from exc


@operation(
    summary="Create an agent",
    tags=["agents"],
    errors=[*_TEMPLATE_WRITE_ERRORS, ConflictError, LimitReachedError],
    request_model=AgentTemplateCreate,
    response_model=AgentTemplateView,
)
async def create_agent(
    name: str,
    kind: str,
    instructions: str,
    environment: TemplateEnvironment | None = None,
    skills: list[StoredFolder] | None = None,
    kind_folders: list[StoredFolder] | None = None,
    tools: TemplateTools | None = None,
    sandbox_profile: str | None = None,
    keep_running: bool = False,
    retention_seconds: int | None = None,
    kind_settings: dict[str, Any] | None = None,
    retry: ToolRetry = RetryLevel.NEVER_REACHED,
    conversions: list[ConversionLine] | None = None,
) -> dict[str, Any]:
    """Create version 1 of the agent template ``name``, owned by the acting principal and private."""
    _refuse_name(name, "name")
    body = _body(
        kind,
        instructions,
        environment,
        skills,
        kind_folders,
        tools,
        sandbox_profile,
        keep_running,
        retention_seconds,
        kind_settings,
        retry,
        conversions,
    )
    require_versioned_store()
    checked = await checked_template(body)
    await _refuse_beyond_calling_session(body)
    async with owned_create(AGENT_TEMPLATE_KIND) as owner:
        await _create_counted(name, checked, owner)
    return await template_view(name)


@operation(
    summary="Add a version of an agent",
    tags=["agents"],
    errors=list(_TEMPLATE_WRITE_ERRORS),
    request_model=AgentTemplateBody,
    response_model=AgentTemplateView,
)
async def save_agent_version(
    name: str,
    kind: str,
    instructions: str,
    environment: TemplateEnvironment | None = None,
    skills: list[StoredFolder] | None = None,
    kind_folders: list[StoredFolder] | None = None,
    tools: TemplateTools | None = None,
    sandbox_profile: str | None = None,
    keep_running: bool = False,
    retention_seconds: int | None = None,
    kind_settings: dict[str, Any] | None = None,
    retry: ToolRetry = RetryLevel.NEVER_REACHED,
    conversions: list[ConversionLine] | None = None,
) -> dict[str, Any]:
    """Add a version of the agent template ``name`` — the whole document — and make it the active one."""
    body = _body(
        kind,
        instructions,
        environment,
        skills,
        kind_folders,
        tools,
        sandbox_profile,
        keep_running,
        retention_seconds,
        kind_settings,
        retry,
        conversions,
    )
    require_versioned_store()
    ownership = await reached_template(name, OwnershipAct.NEW_VERSION)
    checked = await checked_template(body, owner=ownership.owner)
    await _refuse_beyond_calling_session(body)
    async with template_owner_write(name, OwnershipAct.NEW_VERSION):
        try:
            await agent_template_store().save_version(name, checked)
        except DocumentNotFoundError as exc:
            raise NotFoundError(f"agent {name} does not exist") from exc
    return await template_view(name)


@operation(
    summary="Validate an agent",
    tags=["agents"],
    errors=[BadRequestError, OperationFailedError, OwnerUnboundError, ValidationRejectedError],
    request_model=AgentTemplateBody,
    response_model=AgentTemplateValidation,
)
async def validate_agent(
    kind: str,
    instructions: str,
    environment: TemplateEnvironment | None = None,
    skills: list[StoredFolder] | None = None,
    kind_folders: list[StoredFolder] | None = None,
    tools: TemplateTools | None = None,
    sandbox_profile: str | None = None,
    keep_running: bool = False,
    retention_seconds: int | None = None,
    kind_settings: dict[str, Any] | None = None,
    retry: ToolRetry = RetryLevel.NEVER_REACHED,
    conversions: list[ConversionLine] | None = None,
) -> dict[str, Any]:
    """Check a draft against every refusal a create or a new version makes; writes nothing."""
    body = _body(
        kind,
        instructions,
        environment,
        skills,
        kind_folders,
        tools,
        sandbox_profile,
        keep_running,
        retention_seconds,
        kind_settings,
        retry,
        conversions,
    )
    await checked_template(body)
    await _refuse_beyond_calling_session(body)
    return {"valid": True}


@operation(
    summary="Roll an agent back to a version",
    tags=["agents"],
    errors=list(_TEMPLATE_WRITE_ERRORS),
    request_model=AgentTemplateRollback,
    response_model=AgentTemplateView,
)
async def rollback_agent(name: str, version: int) -> dict[str, Any]:
    """Make an existing version of the agent template ``name`` the active one; no copy is made.

    A version whose environment its kind or the acting person may not set now is refused, the active one unchanged.
    """
    require_versioned_store()
    async with template_owner_write(name, OwnershipAct.NEW_VERSION):
        try:
            stored = await template_at(name, version)
        except DocumentVersionNotFoundError as exc:
            raise NotFoundError(f"agent {name} has no version {version}") from exc
        await refuse_environment_beyond_acting_reach(stored.kind, stored.environment)
        await agent_template_store().rollback(name, version)
    return await template_view(name)


@operation(
    summary="Rename an agent",
    tags=["agents"],
    errors=[*_TEMPLATE_WRITE_ERRORS, ConflictError],
    request_model=AgentTemplateRename,
    response_model=AgentTemplateView,
)
async def rename_agent(name: str, new_name: str) -> dict[str, Any]:
    """Re-key the agent template ``name`` to ``new_name``, its versions, tags and ownership moving with it.

    A template with open sessions is not renamed.
    """
    _refuse_name(new_name, "new_name")
    require_versioned_store()
    await reached_template(name, OwnershipAct.EDIT)
    async with _template_without_open_sessions(name), template_owner_write(name, OwnershipAct.EDIT):
        try:
            await agent_template_store().rename(name, new_name)
        except DocumentNotFoundError as exc:
            raise NotFoundError(f"agent {name} does not exist") from exc
        except DocumentExistsError as exc:
            raise ConflictError(f"agent {new_name} already exists", extra={"field": "new_name"}) from exc
    return await template_view(new_name)


@operation(
    summary="Delete an agent",
    tags=["agents"],
    errors=[*_TEMPLATE_WRITE_ERRORS, ConflictError],
    response_model=AgentTemplateDeleted,
    destructive=True,
)
async def delete_agent(name: str) -> dict[str, Any]:
    """Delete the agent template ``name``; its version history is kept. A template with open sessions is not deleted."""
    require_versioned_store()
    await reached_template(name, OwnershipAct.DELETE)
    async with _template_without_open_sessions(name), template_owner_write(name, OwnershipAct.DELETE):
        try:
            await agent_template_store().soft_delete(name)
        except DocumentNotFoundError as exc:
            raise NotFoundError(f"agent {name} does not exist") from exc
    return {"name": name}


@operation(
    summary="Relabel a version of an agent",
    tags=["agents"],
    errors=list(_TEMPLATE_WRITE_ERRORS),
    request_model=AgentTemplateTags,
    response_model=AgentTemplateVersionTags,
)
async def set_agent_version_tags(name: str, version: str, tags: list[str]) -> dict[str, Any]:
    """Replace one version's tags; the version's body is never touched."""
    number = version_number(version)
    require_versioned_store()
    async with template_owner_write(name, OwnershipAct.EDIT):
        try:
            await agent_template_store().set_version_tags(name, number, tags)
        except DocumentVersionNotFoundError as exc:
            raise NotFoundError(f"agent {name} has no version {number}") from exc
    return {"name": name, "version": number, "tags": tags}


__all__ = [
    "create_agent",
    "delete_agent",
    "rename_agent",
    "rollback_agent",
    "save_agent_version",
    "set_agent_version_tags",
    "validate_agent",
]
