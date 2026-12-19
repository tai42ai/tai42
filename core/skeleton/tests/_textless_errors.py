"""Errors whose text method gives no text: it raises, or it returns a value that is none."""

from __future__ import annotations

from typing import Any

import pytest


class RaisingTextError(Exception):
    """An error whose text method raises."""

    def __str__(self) -> str:
        raise LookupError("the error's detail is gone")


class WrongTextError(Exception):
    """An error whose text method returns a dict."""

    def __str__(self) -> Any:
        return {"detail": "no text"}


textless_errors = pytest.mark.parametrize(
    "error", [RaisingTextError(), WrongTextError()], ids=["raises", "returns no text"]
)


__all__ = ["RaisingTextError", "WrongTextError", "textless_errors"]
