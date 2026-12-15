"""A method replaced for a test by a wrap of itself, given back when the test's monkeypatch is undone."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

type _Method = Callable[..., Awaitable[Any]]


def replace_method(patch: pytest.MonkeyPatch, owner: object, name: str, wrap: Callable[[_Method], _Method]) -> None:
    """Replace ``owner``'s coroutine method ``name`` with ``wrap`` of it."""
    patch.setattr(owner, name, wrap(getattr(owner, name)))
