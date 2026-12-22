"""Test-only tools under postponed annotations: each hint is a string only this module's globals resolve."""

from __future__ import annotations

from typing import Annotated

from fastmcp.tools.base import ToolResult
from pydantic import BaseModel
from tai42_contract.app import tai42_app


class Sheet(BaseModel):
    """A model the tools take and return."""

    n: int


@tai42_app.tools.tool
def sheet() -> Sheet:
    """Return one sheet."""
    return Sheet(n=1)


@tai42_app.tools.tool
def sheets() -> list[Sheet]:
    """Return a list of one sheet."""
    return [Sheet(n=1)]


@tai42_app.tools.tool
def number_of(sheet: Annotated[Sheet | None, "the sheet"] = None) -> int:
    """Return the number of ``sheet``."""
    return 0 if sheet is None else sheet.n


@tai42_app.tools.tool
def result_object() -> ToolResult:
    """Return a tool-result object."""
    return ToolResult(structured_content={"n": 1})
