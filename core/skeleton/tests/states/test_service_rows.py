"""The page size of the listing and search doors: the default, the hard cap and the loud refusal."""

from __future__ import annotations

import pytest
from tai42_contract.states.errors import ValueValidationError

from tai42_skeleton.states.service.rows import _page_limit


def test_page_limit_clamps_and_refuses() -> None:
    assert _page_limit(None) == 200
    assert _page_limit(10) == 10
    assert _page_limit(10_000) == 500  # clamped to the hard cap
    with pytest.raises(ValueValidationError, match="positive integer"):
        _page_limit(0)
    with pytest.raises(ValueValidationError, match="positive integer"):
        _page_limit(True)
