"""What the ``keeps`` extension was handed: each wrapped callable's kind by name, each return, each failure.

``CALLER`` is set while the extension's own call of the tool runs.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from pydantic import BaseModel

RETURNS: list[Any] = []
FAILURES: list[Exception] = []
COROUTINE_FUNCTIONS: dict[str, bool] = {}
CALLER: ContextVar[str | None] = ContextVar("handed_returns_caller", default=None)


class Page(BaseModel):
    """A model a tool returns."""

    items: list[int]


OBJECTS: dict[str, Any] = {"list": [0, 1, 2], "model": Page(items=[0, 1, 2])}
