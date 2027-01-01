"""Oracles for the pure body-structure readers — the extension fields' presence rules and the
byte-stable 400s a malformed schema / map payload raises before any store write."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_contract.template import TemplatedText

from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.presets.readers import read_input_map, read_output_map


def test_read_edit_extensions_absent_or_null_carries() -> None:
    assert preset_ops.read_edit_extensions(False, None) is None
    assert preset_ops.read_edit_extensions(True, None) is None


def test_read_edit_extensions_empty_clears() -> None:
    assert preset_ops.read_edit_extensions(True, []) == []


@pytest.mark.parametrize("reader", [read_input_map, read_output_map])
def test_read_map_variants(reader: Callable[[object], object]) -> None:
    parsed = TemplatedText(content="{a: .x}")
    assert reader(None) is None
    assert reader(".x") == ".x"
    assert reader(parsed) is parsed
    assert reader({"content": "{a: .x}"}) == parsed
    with pytest.raises(preset_ops.BadRequestError, match="jq program string or a stored-body reference"):
        reader(42)


def test_read_output_schema_variants() -> None:
    assert preset_ops.read_output_schema(None) is None
    assert preset_ops.read_output_schema({"type": "object"}) == {"type": "object"}
    with pytest.raises(preset_ops.BadRequestError, match="JSON object"):
        preset_ops.read_output_schema("nope")
