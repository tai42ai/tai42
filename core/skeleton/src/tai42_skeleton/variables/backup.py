"""The ``variables`` backup section: every variable whole, a secret's value as the ciphertext its row holds.

A plain value travels in clear; a sealed one base64-encoded and never decrypted, so a restored secret
opens only under the ``CONNECTORS_KEK`` it was sealed with.
"""

from __future__ import annotations

import base64
from typing import Any, Self

from pydantic import Base64Bytes, ValidationError, model_validator
from tai42_contract.backend import ScheduleImportMode
from tai42_contract.backup import BackupSectionReport
from tai42_contract.variables import Variable
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.variables.store import StoredVariable, read_every_variable, restore_variables


class _VariableRow(Variable):
    """One variable as the section holds it: its record beside its sealed value, ``None`` where it holds none."""

    sealed_value_b64: Base64Bytes | None

    @model_validator(mode="after")
    def _require_no_sealed_value_where_plain(self) -> Self:
        if not self.secret and self.sealed_value_b64 is not None:
            raise ValueError("a plain variable holds no sealed value")
        return self


async def export_variables() -> list[dict[str, Any]]:
    """Every variable, a private one among them, in name order."""
    return [
        {
            **stored.record.model_dump(mode="json"),
            "sealed_value_b64": None if stored.sealed_value is None else _encoded(stored.sealed_value),
        }
        for stored in await read_every_variable()
    ]


def _encoded(sealed: bytes) -> str:
    return base64.b64encode(sealed).decode("ascii")


async def import_variables(payload: list[Any], mode: ScheduleImportMode = "skip") -> BackupSectionReport:
    """Restore the variables, each under its archived owner with its archived value, in one transaction.

    A variable is known by its name: ``skip`` leaves the one that stands untouched, ``overwrite``
    replaces it. A row that is no variable is reported and the rest are restored; a database error
    writes nothing.
    """
    report = BackupSectionReport(details={"skipped_existing": 0})
    rows: list[StoredVariable] = []
    for given in payload:
        try:
            row = _VariableRow.model_validate(given)
        except ValidationError as exc:
            name = given.get("name") if isinstance(given, dict) else None
            report.errors.append(f"variable {name!r}: {refusals_text(_VariableRow, exc)}")
            report.skipped += 1
        else:
            rows.append(StoredVariable(row, row.sealed_value_b64))
    for outcome in await restore_variables(rows, overwrite=mode == "overwrite"):
        if outcome == "skipped_existing":
            report.details["skipped_existing"] += 1
        elif outcome == "created":
            report.created += 1
        else:
            report.updated += 1
    return report


__all__ = ["export_variables", "import_variables"]
