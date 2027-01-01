"""Tools under postponed annotations: ``keep``'s hints are the strings ``"dict[str, Any]"``, which only
this module's globals resolve, and no global resolves the one of ``count``'s injected ``factors``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastmcp.dependencies import Depends

if TYPE_CHECKING:
    from collections.abc import Sequence


def keep(payload: dict[str, Any]) -> dict[str, Any]:
    return payload


def _two() -> tuple[int, ...]:
    return (2,)


def count(n: int, factors: Sequence[int] = Depends(_two)) -> int:
    return n * sum(factors)
