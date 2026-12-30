"""Serve the stored agents' active versions from memory, for a test whose code reads them with no store."""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from tai42_contract.sessions import AgentTemplateBody

from tai42_skeleton.sessions.template_store import AgentTemplateStore


def serve_stored_agents(monkeypatch: pytest.MonkeyPatch, bodies: Mapping[str, AgentTemplateBody]) -> list[None]:
    """Make ``bodies`` every stored agent's active body, each at version 3; the list answered grows by one per read."""
    reads: list[None] = []

    async def list_active(_store: AgentTemplateStore) -> dict[str, tuple[int, AgentTemplateBody]]:
        reads.append(None)
        return {name: (3, body) for name, body in bodies.items()}

    monkeypatch.setattr(AgentTemplateStore, "list_active", list_active)
    return reads


__all__ = ["serve_stored_agents"]
