"""A kind's connections setting read as its declared entries: checked at each write and resolution."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from functools import partial

from pydantic import ValidationError
from tai42_contract.agent_kinds import ConnectionEntry, ConnectionsSetting

from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.sessions.kind_registry import installed_kinds
from tai42_skeleton.sessions.kind_setting_writes import CheckedSetting, refuse_kind_setting_writes


def connection_entries_of(declaration: ConnectionsSetting, raw: str) -> Sequence[ConnectionEntry]:
    """``raw``, the value of the setting ``declaration`` names, read as its ``entries`` schema.

    A value the schema refuses raises ``ValueError`` as ``<setting>: <the schema's refusals>``.
    """
    try:
        return declaration.entries.model_validate_json(raw).root
    except ValidationError as exc:
        raise ValueError(f"{declaration.name}: {refusals_text(declaration.entries, exc)}") from exc


def refuse_invalid_connection_entries(changes: Mapping[str, str], stored: Mapping[str, str]) -> None:
    """Refuse a write setting an installed kind's connections setting to a value its entries' schema refuses."""
    refuse_kind_setting_writes(changes, stored, _connections_settings())


def _connections_settings() -> Iterator[CheckedSetting]:
    for installed in installed_kinds():
        declaration = installed.kind.connections_setting
        if declaration is not None:
            yield declaration.name, partial(connection_entries_of, declaration)


__all__ = ["connection_entries_of", "refuse_invalid_connection_entries"]
