"""The page-size bound the paged read doors share."""

from __future__ import annotations

import pytest

from tai42_skeleton.operations._paging import page_limit
from tai42_skeleton.operations.errors import BadRequestError


def test_page_limit_caps_the_size_and_refuses_one_below_one() -> None:
    assert page_limit(10, max_page_size=50) == 10
    assert page_limit(500, max_page_size=50) == 50
    with pytest.raises(BadRequestError, match="page_size must be >= 1"):
        page_limit(0, max_page_size=50)
