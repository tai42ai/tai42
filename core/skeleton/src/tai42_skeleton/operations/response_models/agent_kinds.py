"""Response models for the agent-kinds listing."""

from __future__ import annotations

from pydantic import BaseModel, JsonValue
from tai42_contract.agent_kinds import KindCapabilities


class AgentKindEntry(BaseModel):
    """One installed kind: its item's one line, capabilities, settings schema, skills directory and sign-in."""

    name: str
    description: str
    capabilities: KindCapabilities
    kind_settings_schema: JsonValue
    skills_path: str
    signin_connector: str | None


class AgentKindListing(BaseModel):
    """Every installed kind and their ``total`` count."""

    items: list[AgentKindEntry]
    total: int
