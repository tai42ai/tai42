"""Test-only tools over a page: ``page`` answers it; ``row`` and ``open_row`` answer its row, stated in a signature."""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tests.tools._restated_returns import Page, counted


@tai42_app.tools.tool
def page() -> Page:
    """Return a page of two items."""
    return Page(items=[1, 2])


@tai42_app.tools.tool
@counted
def row() -> Page:
    """Count a page of two items."""
    return Page(items=[1, 2])


@tai42_app.tools.tool
@counted
def open_row(**extra: Any) -> Page:
    """Count a page of two items, whatever else is given."""
    return Page(items=[1, 2])
