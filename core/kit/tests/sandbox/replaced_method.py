"""A method replaced for a test by a wrap of itself, given back when the test's monkeypatch is undone."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

type Method = Callable[..., Awaitable[Any]]
"""A coroutine method as :func:`replace_method` hands it to a wrap, and as the wrap gives it back."""


def replace_method(patch: pytest.MonkeyPatch, owner: object, name: str, wrap: Callable[[Method], Method]) -> None:
    """Replace ``owner``'s coroutine method ``name`` with ``wrap`` of it."""
    patch.setattr(owner, name, wrap(getattr(owner, name)))
