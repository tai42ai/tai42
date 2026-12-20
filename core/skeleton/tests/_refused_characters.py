"""Failure texts holding a character Postgres or Redis refuses, each with the text a store holds for it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

_PARAMETERS = pytest.mark.parametrize(
    ("text", "held"), [("cut\x00off", "cut\ufffdoff"), ("lone \ud83d", "lone \ufffd")], ids=["NUL", "lone surrogate"]
)


def refused_characters[**P](test: Callable[P, Any]) -> Callable[P, Any]:
    """Run ``test`` on each failure's ``text`` and the text ``held`` for it, with the logs kept out of its report.

    The raised text is logged as it is, and a parallel run cannot send a report that holds a lone surrogate.
    """
    return pytest.mark.usefixtures("logs_unreported")(_PARAMETERS(test))


__all__ = ["refused_characters"]
