"""The stored form of a checkpoint thread's name on Redis: one form per name, read back to the name, in characters the
store's search index takes as they are."""

from __future__ import annotations

import re

import pytest
from tai42_contract.errors import ErrorKind

from tai42_kit.llm.checkpoint.redis_thread_name import (
    MAX_STORED_NAME_BYTES,
    CheckpointThreadNameError,
    decode_thread_name,
    encode_thread_name,
    encode_thread_name_for_write,
)

_CHARACTERS = [chr(code) for code in range(0x180)] + ["\u2028", "\u3000", "\u0130", "\u6f22", "\U0001f600"]
_NAMES = [name for c in _CHARACTERS for name in (c, f"x{c}y", f"{c}x", f"x{c}")] + ["", "a%2cb", "%", "%%41"]


def test_every_name_reads_back_from_a_form_of_its_own() -> None:
    stored = {name: encode_thread_name(name) for name in _NAMES}
    assert {name: decode_thread_name(form) for name, form in stored.items()} == {name: name for name in _NAMES}
    assert len(set(stored.values())) == len(set(_NAMES))
    assert [form for form in stored.values() if not re.fullmatch(r"[a-z0-9._%-]*", form)] == []


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("order-1.2_a", "order-1.2_a"),
        ("model-call:svc:a|b", "model-call%3asvc%3aa%7cb"),
        ("Case", "%43ase"),
        ("Doe, Jane", "%44oe%2c%20%4aane"),
        ("\u00e9", "%c3%a9"),
        ("a%2cb", "a%252cb"),
    ],
)
def test_only_lowercase_letters_digits_and_three_signs_stay_as_they_are(name: str, stored: str) -> None:
    assert encode_thread_name(name) == stored


def test_a_name_that_is_no_text_is_stored_as_its_text() -> None:
    assert encode_thread_name(7) == "7"


def test_a_name_is_storable_up_to_the_limit_of_its_stored_form() -> None:
    longest = "," * (MAX_STORED_NAME_BYTES // 3) + "a" * (MAX_STORED_NAME_BYTES % 3)
    assert encode_thread_name_for_write(longest) == encode_thread_name(longest)
    assert len(encode_thread_name(longest)) == MAX_STORED_NAME_BYTES
    with pytest.raises(CheckpointThreadNameError) as refused:
        encode_thread_name_for_write(longest + "a")
    assert refused.value.__tai_error_kind__ is ErrorKind.BAD_INPUT
    assert str(refused.value) == (
        "the thread's name takes 4097 bytes as the redis checkpoint store keeps it, over its limit of 4096 bytes"
    )
