"""A page, its row, and ``counted``, which answers a page's row and states so in its signature alone."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel


class Page(BaseModel):
    """What a counted function returns, and all its own hint says."""

    items: list[int]


class Row(BaseModel):
    """What the counted function answers."""

    count: int


def counted(func: Callable[..., Any]) -> Callable[..., Any]:
    """``func`` answering the row of its page: ``__signature__`` returns a ``Row``, the hints it carries a ``Page``."""

    @functools.wraps(func)
    def count(*args: Any, **kwargs: Any) -> Any:
        return Row(count=len(func(*args, **kwargs).items))

    count.__signature__ = inspect.signature(func).replace(return_annotation=Row)  # pyright: ignore[reportAttributeAccessIssue] - a decorator restates a signature so; a wrapper's type declares none
    return count
