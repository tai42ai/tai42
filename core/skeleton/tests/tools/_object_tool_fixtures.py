"""Test-only tools that are objects a call runs, not functions."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from tai42_contract.app import tai42_app
from tests.tools._object_tool_base import Tripling


class _Doubled:
    """An object that is called as a function is."""

    __name__ = "called_object"

    def __call__(self, number: int) -> dict[str, int]:
        """Return twice ``number``."""
        return {"number": number * 2}


class _Annotated:
    """An object whose attributes bear its parameters' names under other types."""

    limit: int
    number: str
    __name__ = "annotated_object"

    def __call__(self, number: int, limit: int | None = None) -> dict[str, int | None]:
        """Return twice ``number``, and ``limit``."""
        return {"number": number * 2, "limit": limit}


class _Open:
    """An object that takes any argument."""

    __name__ = "open_object"

    def __call__(self, number: int, **extra: int) -> dict[str, int]:
        """Return twice ``number``, and every other argument."""
        return {"number": number * 2, **extra}


class _Inheriting(Tripling):
    """A tool whose call is written in its base's module."""

    __name__ = "inheriting_object"


class _Undescribed:
    __name__ = "undescribed_object"

    def __call__(self, number: int) -> dict[str, int]:
        """Return ``number`` as it is."""
        return {"number": number}


class _Decorated:
    """An object that presents the function it wraps."""

    def __init__(self, func: Callable[..., Any]) -> None:
        functools.update_wrapper(self, func)
        self._func = func

    def __call__(self, **arguments: Any) -> Any:
        return self._func(**arguments)


@_Decorated
def decorated(number: int, limit: int | None = None) -> dict[str, int | None]:
    """Return ``number`` and ``limit``."""
    return {"number": number, "limit": limit}


def undocumented(number: int) -> dict[str, int]:
    return {"number": number}


def _times(number: int, factor: int) -> dict[str, int]:
    """Return ``number`` times ``factor``."""
    return {"number": number * factor}


_tripled = functools.partial(_times, factor=3)
_tripled.__name__ = "partial_function"  # pyright: ignore[reportAttributeAccessIssue] - a partial takes the name it is given, and binds under it
_tripled.__module__ = __name__

tai42_app.tools.tool(_Doubled())
tai42_app.tools.tool(_Annotated())
tai42_app.tools.tool(_Open())
tai42_app.tools.tool(_Inheriting())
tai42_app.tools.tool(_Undescribed())
tai42_app.tools.tool(decorated)
tai42_app.tools.tool(undocumented)
tai42_app.tools.tool(_tripled)
