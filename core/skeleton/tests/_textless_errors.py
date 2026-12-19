"""Errors whose text method gives no text: it raises, or it returns a value that is none."""

from __future__ import annotations

from typing import Any, cast

import pytest


class RaisingTextError(Exception):
    """An error whose text method raises."""

    def __str__(self) -> str:
        raise LookupError("the error's detail is gone")


class WrongTextError(Exception):
    """An error whose text method returns a dict."""

    def __str__(self) -> Any:
        return {"detail": "no text"}


def textless[E: Exception](of: type[E]) -> E:
    """An error of a subclass of ``of`` whose text method raises, made with none of the arguments ``of`` takes."""
    error = type(f"Textless{of.__name__}", (of,), {"__str__": RaisingTextError.__str__})
    return cast("E", error.__new__(error))


textless_errors = pytest.mark.parametrize(
    "error", [RaisingTextError(), WrongTextError()], ids=["raises", "returns no text"]
)


__all__ = ["RaisingTextError", "WrongTextError", "textless", "textless_errors"]
