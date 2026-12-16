"""A write's kind settings read by their readers: only a changed value is read, every refusal named."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_skeleton.sessions.kind_setting_writes import refuse_kind_setting_writes


def _refusing(setting: str, read: list[str]) -> Callable[[str], object]:
    def reader(value: str) -> object:
        read.append(value)
        raise ValueError(f"{setting}: refused {value}")

    return reader


def test_every_changed_value_its_reader_refuses_is_named_one_per_line() -> None:
    read: list[str] = []
    with pytest.raises(ValueError, match=r"\AFIRST: refused one\nSECOND: refused two\Z"):
        refuse_kind_setting_writes(
            {"FIRST": "one", "SECOND": "two"},
            {},
            [("FIRST", _refusing("FIRST", read)), ("SECOND", _refusing("SECOND", read))],
        )
    assert read == ["one", "two"]


def test_a_value_the_stored_env_already_holds_or_the_write_leaves_unset_is_not_read() -> None:
    read: list[str] = []
    refuse_kind_setting_writes(
        {"KEPT": "same", "EMPTIED": ""},
        {"KEPT": "same"},
        [
            ("KEPT", _refusing("KEPT", read)),
            ("EMPTIED", _refusing("EMPTIED", read)),
            ("ABSENT", _refusing("ABSENT", read)),
        ],
    )
    assert read == []


def test_a_value_its_reader_accepts_passes() -> None:
    read: list[str] = []
    refuse_kind_setting_writes({"GOOD": "fine"}, {"GOOD": "old"}, [("GOOD", read.append)])
    assert read == ["fine"]
