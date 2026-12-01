"""The refusals of a kind's registration: what its declaration says against itself and against its item."""

from __future__ import annotations

from collections.abc import Collection
from pathlib import PurePosixPath

from tai42_contract.agent_kinds.kind import AgentKind


def _skills_path_inside_workspace(path: str) -> bool:
    candidate = PurePosixPath(path)
    return bool(path) and not candidate.is_absolute() and ".." not in candidate.parts


def kind_registration_refusals(kind: AgentKind, shipped_connectors: Collection[str]) -> list[str]:
    """Every refusal of ``kind``'s registration; ``shipped_connectors`` are the ids of the connectors its item ships."""
    refusals: list[str] = []
    if kind.signin_connector is not None and kind.signin_connector not in shipped_connectors:
        refusals.append(
            f"agent kind {kind.name}: signin_connector {kind.signin_connector} names no connector its item ships"
        )
    if kind.signin_fallback_setting is not None and kind.signin_fallback_setting in kind.credential_settings:
        setting = kind.signin_fallback_setting
        refusals.append(f"agent kind {kind.name}: {setting} is both a credential setting and its sign-in fall-back")
    if not _skills_path_inside_workspace(kind.skills_path):
        refusals.append(f"agent kind {kind.name}: skills_path {kind.skills_path} is not a directory inside /workspace")
    return refusals


__all__ = ["kind_registration_refusals"]
