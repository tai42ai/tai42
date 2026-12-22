"""The bodies the agent-template family's writes read."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.sessions import AgentTemplateBody


class AgentTemplateCreate(AgentTemplateBody):
    """A template's version 1: its name and its fields."""

    name: str


class AgentTemplateRollback(BaseModel):
    """The version a rollback makes active."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


class AgentTemplateRename(BaseModel):
    """A template's new name."""

    model_config = ConfigDict(extra="forbid")

    new_name: str


class AgentTemplateTags(BaseModel):
    """A version's new tags."""

    model_config = ConfigDict(extra="forbid")

    tags: list[str]


__all__ = [
    "AgentTemplateCreate",
    "AgentTemplateRename",
    "AgentTemplateRollback",
    "AgentTemplateTags",
]
