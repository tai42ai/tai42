"""Test infrastructure for the builtin management tools.

``bind_app`` swaps in a fake app impl for the duration of a test (the fan-out
tools reach ``app.tools`` / ``app.admin`` / ``app.backends``) and restores the
previous binding afterwards.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack

import pytest
from tai42_contract.app import tai42_app


@pytest.fixture
def bind_app() -> Iterator[object]:
    """Yield a binder that installs a fake ``tai42_app`` impl and restores the
    previous one on teardown."""
    with ExitStack() as stack:

        def _bind(fake: object) -> object:
            stack.enter_context(tai42_app.bound(fake))
            return fake

        yield _bind
