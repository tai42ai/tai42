"""A metadata filter's match against decoded producer metadata."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.monitoring.metadata_filter import metadata_matches


@pytest.mark.parametrize(
    ("metadata", "wanted", "matched"),
    [
        ({"k": "v", "n": 3}, {"k": "v"}, True),
        ({"k": "v", "n": 3}, {"k": "v", "n": "3"}, True),
        ({"flag": True, "obj": {"a": 1}}, {"flag": "true", "obj": '{"a":1}'}, True),
        ({"k": "v"}, {"k": "w"}, False),
        ({"k": "v"}, {"other": "v"}, False),
        (None, {"k": "v"}, False),
        (None, {}, True),
    ],
)
def test_every_entry_matches_the_string_form(metadata: dict[str, Any] | None, wanted: dict[str, str], matched: bool):
    assert metadata_matches(metadata, wanted) is matched
