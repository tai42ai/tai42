"""The conflicted records of one worker: the displaced key's form, and what each record reads."""

from __future__ import annotations

import pytest
from tai42_contract.presets import PresetBody

from tai42_skeleton.presets.manager import preset_name_refusal
from tai42_skeleton.presets.quarantine import ConflictedPresets, PresetRecord, displaced_key, displaced_key_name

_RECORD = PresetRecord(record_id=1, version=1, body=PresetBody(base_tool="echo", description="d"))


@pytest.mark.parametrize("n", [1, 12])
def test_a_displaced_key_names_what_it_was_made_from_and_is_no_preset_name(n: int) -> None:
    key = displaced_key("relay", n)
    assert key == f"relay~{n}"
    assert displaced_key_name(key) == "relay"
    assert preset_name_refusal(key) is not None


@pytest.mark.parametrize("name", ["relay", "relay~", "relay~0", "relay~01", "relay~x", "~1", "re/lay~1", "relay~1~2"])
def test_any_other_text_is_no_displaced_key(name: str) -> None:
    assert displaced_key_name(name) is None
    assert name not in ConflictedPresets()


def test_a_displaced_record_reads_the_name_it_lost_and_any_other_reads_none() -> None:
    held = ConflictedPresets()
    held.hold("status", "its map is refused", _RECORD)
    held.hold_displaced("relay", "relay", _RECORD)
    assert [(name, held.reason(name), held.displaced_from(name)) for name in ("status", "relay", "relay~1", "x")] == [
        ("status", "its map is refused", None),
        ("relay", "its name 'relay' is taken", "relay"),
        ("relay~1", "its name 'relay' is taken", "relay"),
        ("x", None, None),
    ]
    assert held.names() == {"status", "relay"}
    held.drop("relay")
    assert "relay" not in held
    held.clear()
    assert held.records() == {}
