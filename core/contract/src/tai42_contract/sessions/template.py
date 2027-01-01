"""The agent template: a versioned document of kind ``agent`` that says what a session is made of."""

from __future__ import annotations

from typing import Any, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.sandbox.models import PreparedEnvironmentPackages
from tai42_contract.sessions.stored_folder import StoredFolder
from tai42_contract.tools.retry import RetryLevel, ToolRetry

#: The versioned-document store's kind of a template.
AGENT_TEMPLATE_DOCUMENT_KIND: Final = "agent"

#: The template as an owned kind, a team thing.
AGENT_TEMPLATE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="agents", feature="agents", noun=KindNoun(one="agent", many="agents")
)


class TemplateEnvironment(BaseModel):
    """What a template adds to its kind's engine environment: packages, or an image replacing the kind's base."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    image: str | None = None
    packages: PreparedEnvironmentPackages | None = None


def tools_entry_refusal(entry: str) -> str | None:
    """The refusal of a ``tools`` entry that is neither a tool name nor a pattern whose one ``*`` ends it."""
    if entry and "*" not in entry[:-1]:
        return None
    return f"invalid tools entry '{entry}': a tool name or a pattern ending in *"


#: A template's ``tools``: tool names and trailing-``*`` patterns, or ``all-readable`` for every tool its owner reads.
TemplateTools = list[str] | Literal["all-readable"]


def is_tool_pattern(entry: str) -> bool:
    """Whether a ``tools`` entry is a trailing-``*`` pattern rather than a tool name."""
    return entry.endswith("*")


class AgentTemplateBody(BaseModel):
    """The fields every version of a template stores.

    ``kind_settings`` is the kind's, opaque to the platform; ``kind_folders`` are the stored folders
    its kind reads by ``name``.

    ``tools`` absent is the deployment default; ``retry`` is the choice every tool call of the agent is
    made at; ``sandbox_profile``, a profile's name, absent is the deployment's default profile;
    ``retention_seconds``, how long an ended session stays before it is removed, absent is the
    deployment's; ``conversions`` are the lines the files handed to its sessions are converted by. The
    rules each field's value meets past its type and bound are the platform's refusals at a save, not
    this model's.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(min_length=1)
    instructions: str
    environment: TemplateEnvironment = Field(default_factory=TemplateEnvironment)
    skills: list[StoredFolder] = Field(default_factory=list[StoredFolder])
    kind_folders: list[StoredFolder] = Field(default_factory=list[StoredFolder])
    tools: TemplateTools | None = None
    retry: ToolRetry = RetryLevel.NEVER_REACHED
    sandbox_profile: str | None = None
    keep_running: bool = False
    retention_seconds: int | None = Field(default=None, gt=0)
    kind_settings: dict[str, Any] = Field(default_factory=dict[str, Any])
    conversions: list[ConversionLine] = Field(default_factory=list[ConversionLine])


class AgentTemplate(AgentTemplateBody):
    """One version of a template as a reader receives it: its name, its version and its body."""

    name: str = Field(min_length=1)
    version: int = Field(ge=1)


class AgentTemplateOwnership(OwnedRecord):
    """A template's ownership fields: one record per template, shared by every version, never fired by itself."""

    ownership_kind: ClassVar[OwnedKind] = AGENT_TEMPLATE_KIND


__all__ = [
    "AGENT_TEMPLATE_DOCUMENT_KIND",
    "AGENT_TEMPLATE_KIND",
    "AgentTemplate",
    "AgentTemplateBody",
    "AgentTemplateOwnership",
    "TemplateEnvironment",
    "TemplateTools",
    "is_tool_pattern",
    "tools_entry_refusal",
]
