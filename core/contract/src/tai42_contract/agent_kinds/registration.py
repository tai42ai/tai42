"""The refusals of a kind's registration: what its declaration says against itself and against its item."""

from __future__ import annotations

from collections.abc import Collection
from itertools import combinations
from pathlib import PurePosixPath

from tai42_contract.agent_kinds.kind import AgentKind


def _skills_path_inside_workspace(path: str) -> bool:
    candidate = PurePosixPath(path)
    return bool(path) and not candidate.is_absolute() and ".." not in candidate.parts


def _named(setting: str | None) -> set[str]:
    return set() if setting is None else {setting}


def _setting_roles(kind: AgentKind) -> list[tuple[str, set[str]]]:
    """Each role a kind names settings in, in the order a refusal names two of them, with its settings."""
    connections = kind.connections_setting
    return [
        ("a credential setting", set(kind.credential_settings)),
        ("its connections setting", _named(None if connections is None else connections.name)),
        ("its sign-in fall-back", _named(kind.signin_fallback_setting)),
    ]


def kind_registration_refusals(
    kind: AgentKind, *, shipped_connectors: Collection[str], item_signin_fallback_setting: str | None
) -> list[str]:
    """Every refusal of ``kind``'s registration against its item.

    ``shipped_connectors`` are the ids of the connectors the item ships and
    ``item_signin_fallback_setting`` the sign-in fall-back setting it declares.
    """
    refusals: list[str] = []
    if kind.signin_connector is not None and kind.signin_connector not in shipped_connectors:
        refusals.append(
            f"agent kind {kind.name}: signin_connector {kind.signin_connector} names no connector its item ships"
        )
    if kind.signin_fallback_setting is not None and kind.signin_connector is None:
        refusals.append(
            f"agent kind {kind.name}: signin_fallback_setting {kind.signin_fallback_setting} names no signin_connector"
        )
    refusals.extend(
        f"agent kind {kind.name}: its item ships connector {connector}, which signin_connector does not name"
        for connector in sorted(shipped_connectors)
        if connector != kind.signin_connector
    )
    if kind.signin_fallback_setting is not None and kind.signin_fallback_setting != item_signin_fallback_setting:
        refusals.append(
            f"agent kind {kind.name}: signin_fallback_setting {kind.signin_fallback_setting} "
            "is not declared by its item"
        )
    if item_signin_fallback_setting is not None and item_signin_fallback_setting != kind.signin_fallback_setting:
        refusals.append(
            f"agent kind {kind.name}: its item declares signin_fallback_setting {item_signin_fallback_setting}, "
            "which the kind's signin_fallback_setting does not name"
        )
    for (first_role, first_settings), (second_role, second_settings) in combinations(_setting_roles(kind), 2):
        refusals.extend(
            f"agent kind {kind.name}: {setting} is both {first_role} and {second_role}"
            for setting in sorted(first_settings & second_settings)
        )
    if not _skills_path_inside_workspace(kind.skills_path):
        refusals.append(f"agent kind {kind.name}: skills_path {kind.skills_path} is not a directory inside /workspace")
    return refusals


__all__ = ["kind_registration_refusals"]
