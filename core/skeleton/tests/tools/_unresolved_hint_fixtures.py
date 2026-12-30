"""Test-only tools with an argument the server injects, whose hint no schema reads and which may not resolve."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from fastmcp import Context
from fastmcp.dependencies import Depends
from tai42_contract.app import tai42_app

if TYPE_CHECKING:
    from typing import SupportsInt


def _two() -> int:
    return 2


@tai42_app.tools.tool
def injected(number: int, factor: SupportsInt = Depends(_two)) -> dict[str, int]:  # noqa: B008
    """Return ``number`` times a factor the caller does not give."""
    return {"number": number * int(factor)}


@tai42_app.tools.tool
def injected_missing(number: int, factor: functools.nothing_here = Depends(_two)) -> dict[str, int]:  # noqa: B008  # pyright: ignore[reportAttributeAccessIssue]
    """Return ``number`` times a factor whose hint names nothing its module holds."""
    return {"number": number * factor}


@tai42_app.tools.tool
def told_who_asks(number: int, ctx: Context) -> dict[str, int]:
    """Return ``number``, the server's context at hand."""
    assert ctx is not None
    return {"number": number}
