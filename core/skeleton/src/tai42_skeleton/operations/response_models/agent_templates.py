"""Response models for the agent-template family."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, RootModel
from tai42_contract.sessions import AgentTemplateBody, TemplateTools


class AgentTemplateEntry(BaseModel):
    """One template of the one list: its name, its kind and its active version, with its ownership fields."""

    name: str
    kind: str
    version: int
    owner: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None
    enabled: bool


class AgentTemplateListing(BaseModel):
    """The templates in the caller's reach and their ``total`` count."""

    items: list[AgentTemplateEntry]
    total: int


class AgentTemplateView(AgentTemplateBody):
    """One template's active version: its name, its version number, its fields and its ownership fields.

    Read from the stored body, so a field the template left out reads as unset.
    """

    name: str
    version: int
    owner: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None
    enabled: bool
    transferred_by: str | None = None
    transferred_at: datetime | None = None


class AgentTemplateVersionView(BaseModel):
    """One version of a template: its number, its body, its tags and whether it is the active one."""

    version: int
    body: AgentTemplateBody
    tags: list[str]
    created_at: str
    is_current: bool


class AgentTemplateVersionList(RootModel[list[AgentTemplateVersionView]]):
    """Every version of a template, the active one marked."""


class AgentTemplateVersionTags(BaseModel):
    """A version's tags after a relabel."""

    name: str
    version: int
    tags: list[str]


class AgentTemplateDeleted(BaseModel):
    """The name of the template deleted."""

    name: str


class AgentTemplateValidation(BaseModel):
    """A draft every refusal of the create passed."""

    valid: Literal[True]


class AgentTemplateDefaults(BaseModel):
    """What a template takes where it names none of its own: the default tools and the default agent file's text."""

    tools: TemplateTools
    instructions: str
