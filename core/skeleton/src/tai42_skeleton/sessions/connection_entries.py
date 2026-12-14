"""A kind's connections setting read as its declared entries: checked at each write and resolution."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from pydantic import ValidationError
from tai42_contract.agent_kinds import ConnectionEntry, ConnectionsSetting
from tai42_kit.settings import present_env_value

from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.sessions.kind_registry import installed_kinds


def connection_entries_of(declaration: ConnectionsSetting, raw: str) -> Sequence[ConnectionEntry]:
    """``raw``, the value of the setting ``declaration`` names, read as its ``entries`` schema.

    A value the schema refuses raises ``ValueError`` as ``<setting>: <the schema's refusals>``.
    """
    try:
        return declaration.entries.model_validate_json(raw).root
    except ValidationError as exc:
        raise ValueError(f"{declaration.name}: {refusals_text(declaration.entries, exc)}") from exc


def refuse_invalid_connection_entries(changes: Mapping[str, str], stored: Mapping[str, str]) -> None:
    """Refuse a write setting an installed kind's connections setting to a value its entries' schema refuses.

    Change-aware: a value the write sets as the stored env holds it is not read again. Raises
    ``ValueError`` naming every refused setting, one per line, before anything is written.
    """
    refusals: list[str] = []
    for installed in installed_kinds():
        declaration = installed.kind.connections_setting
        if declaration is None:
            continue
        value = present_env_value(changes, declaration.name)
        if value is None or value == present_env_value(stored, declaration.name):
            continue
        try:
            connection_entries_of(declaration, value)
        except ValueError as exc:
            refusals.append(str(exc))
    if refusals:
        raise ValueError("\n".join(refusals))


__all__ = ["connection_entries_of", "refuse_invalid_connection_entries"]
