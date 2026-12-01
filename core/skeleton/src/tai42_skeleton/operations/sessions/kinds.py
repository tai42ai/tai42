"""``GET /api/agent-kinds`` — the installed agent kinds, read in process."""

from __future__ import annotations

from typing import Any

from tai42_skeleton.operations import operation
from tai42_skeleton.operations.response_models.agent_kinds import AgentKindListing
from tai42_skeleton.operations.sessions.kind_registry import InstalledKind, installed_kinds


def _kind_entry(installed: InstalledKind) -> dict[str, Any]:
    kind = installed.kind
    return {
        "name": kind.name,
        "description": installed.description,
        "capabilities": kind.capabilities,
        "kind_settings_schema": kind.kind_settings_schema.model_json_schema(),
        "skills_path": kind.skills_path,
        "signin_connector": kind.signin_connector,
    }


@operation(summary="List the installed agent kinds", tags=["agents"], response_model=AgentKindListing)
async def list_agent_kinds() -> dict[str, Any]:
    """Every installed agent kind, each with its description, capabilities, settings schema, skills path and sign-in."""
    items = [_kind_entry(installed) for installed in installed_kinds()]
    return {"items": items, "total": len(items)}


__all__ = ["list_agent_kinds"]
