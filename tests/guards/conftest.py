"""The time limit of the tests that follow the product's calls."""

from __future__ import annotations

from pathlib import Path

import pytest

_HERE = Path(__file__).parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Give each test of this directory its own time limit."""
    for item in items:
        if item.path.is_relative_to(_HERE):
            # The first test that asks builds the call graph of the whole product: 57 to 258 seconds on one host, by its
            # load, and no hang.
            item.add_marker(pytest.mark.timeout(480))
