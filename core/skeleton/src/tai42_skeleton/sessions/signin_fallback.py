"""The stored env's writes of an installed kind's sign-in fall-back setting, each read as its connector's credential."""

from __future__ import annotations

from collections.abc import Mapping

from tai42_contract.agent_kinds import signin_fallback_value
from tai42_kit.settings import present_env_value

from tai42_skeleton.sessions.kind_registry import installed_kinds


def refuse_invalid_signin_fallbacks(changes: Mapping[str, str], stored: Mapping[str, str]) -> None:
    """Refuse a write setting an installed kind's fall-back setting to a value that is no credential of its connector.

    Change-aware: a value the write sets as the stored env holds it is not read again. Raises
    ``ValueError`` naming every refused setting, one per line, before anything is written.
    """
    refusals: list[str] = []
    for installed in installed_kinds():
        setting = installed.kind.signin_fallback_setting
        if setting is None or installed.connector is None:
            continue
        value = present_env_value(changes, setting)
        if value is None or value == present_env_value(stored, setting):
            continue
        try:
            signin_fallback_value(setting, installed.connector, value)
        except ValueError as exc:
            refusals.append(str(exc))
    if refusals:
        raise ValueError("\n".join(refusals))


__all__ = ["refuse_invalid_signin_fallbacks"]
