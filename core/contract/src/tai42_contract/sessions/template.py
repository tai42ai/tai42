"""The agent template: a versioned document of kind ``agent`` that says what a session is made of."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.sandbox.models import PreparedEnvironmentPackages, SandboxNetwork

#: The versioned-document store's kind of a template.
AGENT_TEMPLATE_DOCUMENT_KIND: Final = "agent"

#: The template as an owned kind, a team thing.
AGENT_TEMPLATE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="agents", noun=KindNoun(one="agent", many="agents")
)


class TemplateEnvironment(BaseModel):
    """What a template adds to its kind's engine environment: packages, or an image replacing the kind's base."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    image: str | None = None
    packages: PreparedEnvironmentPackages | None = None


class TemplateSkill(BaseModel):
    """A skill a session's build writes under its kind's ``skills_path``: its name there and its stored file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    source: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        # The name is the one path segment the skill is written under in the kind's skills directory.
        if not value or "/" in value or value in {".", ".."}:
            raise ValueError(f"skill name {value!r} must be one path segment: not empty, no '/', not '.' or '..'")
        return value


def _check_tools(value: list[str] | str) -> list[str] | str:
    """Each entry of a ``tools`` list is a tool name, or a pattern whose one ``*`` is its last character."""
    if isinstance(value, list):
        for entry in value:
            if not entry:
                raise ValueError("a tools entry must not be empty")
            if "*" in entry[:-1]:
                raise ValueError(f"tools entry {entry!r}: a pattern's '*' is its last character")
    return value


#: A template's ``tools``: tool names and trailing-``*`` patterns, or ``all-readable`` for every tool its owner reads.
TemplateTools = Annotated[list[str] | Literal["all-readable"], AfterValidator(_check_tools)]


def is_tool_pattern(entry: str) -> bool:
    """Whether a ``tools`` entry is a trailing-``*`` pattern rather than a tool name."""
    return entry.endswith("*")


class AgentTemplateBody(BaseModel):
    """The fields every version of a template stores; ``kind_settings`` is the kind's, opaque to the platform.

    ``tools`` absent is the deployment default; ``network`` absent is the opener's reach.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(min_length=1)
    instructions: str
    environment: TemplateEnvironment = Field(default_factory=TemplateEnvironment)
    skills: list[TemplateSkill] = Field(default_factory=list[TemplateSkill])
    tools: TemplateTools | None = None
    network: SandboxNetwork | None = None
    keep_running: bool = False
    kind_settings: dict[str, Any] = Field(default_factory=dict[str, Any])

    @field_validator("skills")
    @classmethod
    def _check_skill_names(cls, value: list[TemplateSkill]) -> list[TemplateSkill]:
        names = [skill.name for skill in value]
        if len(names) != len(set(names)):
            raise ValueError("two skills share one name")
        return value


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
    "TemplateSkill",
    "TemplateTools",
    "is_tool_pattern",
]
