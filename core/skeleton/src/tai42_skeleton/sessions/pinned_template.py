"""A template version read by its pinned number: a read, never an act on the template."""

from __future__ import annotations

from typing import Any

from tai42_contract.sessions import AgentTemplate
from tai42_contract.versioning.errors import DocumentVersionNotFoundError

from tai42_skeleton.sessions.template_store import agent_template_store, stored_template_body


def _template(name: str, version: int, stored: dict[str, Any]) -> AgentTemplate:
    return AgentTemplate(name=name, version=version, **stored_template_body(stored).model_dump())


async def template_at(name: str, version: int) -> AgentTemplate:
    """The template ``name`` at ``version``, as its kind receives it; a deleted one is not found."""
    return _template(name, version, (await agent_template_store().version(name, version)).body)


async def held_template_at(name: str, version: int) -> AgentTemplate:
    """The template ``name`` at ``version`` for the holder of a session pinned to it, a deleted one read too.

    The template that stands is read first, then the newest deleted one of that name that has the version.
    """
    try:
        return await template_at(name, version)
    except DocumentVersionNotFoundError:
        return _template(name, version, await agent_template_store().deleted_version_body(name, version))


__all__ = ["held_template_at", "template_at"]
