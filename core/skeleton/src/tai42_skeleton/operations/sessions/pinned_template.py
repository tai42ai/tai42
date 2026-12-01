"""A template version read by its pinned number: a read, never an act on the template."""

from __future__ import annotations

from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.operations.sessions.template_store import agent_template_store, stored_template_body


async def template_at(name: str, version: int) -> AgentTemplate:
    """The template ``name`` at ``version``, as its kind receives it."""
    stored = await agent_template_store().version(name, version)
    body = stored_template_body(stored.body)
    return AgentTemplate(name=name, version=version, **body.model_dump())


__all__ = ["template_at"]
