"""Keyset paging: the cursor codec round trip, a token safe in a URL and an argument, refusals, and the page cut."""

from __future__ import annotations

import re

import pytest
from tai42_contract.errors import ErrorKind, error_kind

from tai42_kit.utils.keyset_paging import MalformedCursorError, decode_cursor, pack_cursor, page_past


def _parts(*parts: str) -> tuple[str, ...]:
    return parts


def test_a_packed_cursor_decodes_to_its_parts() -> None:
    cursor = pack_cursor("2026-12-06T10:00:00.123456+00:00", "a b/c?d", "")
    assert decode_cursor(cursor, 3, _parts) == ("2026-12-06T10:00:00.123456+00:00", "a b/c?d", "")


def test_a_cursor_is_one_url_and_argument_safe_token() -> None:
    cursor = pack_cursor("agent", "a", "person", "p-1")
    assert re.fullmatch(r"[A-Za-z0-9_-]+", cursor)


def test_a_part_holding_the_separator_is_refused() -> None:
    with pytest.raises(ValueError, match="NUL"):
        pack_cursor("a\x00b")


@pytest.mark.parametrize("cursor", ["not a token!", "%%%", "w", pack_cursor("a", "b"), pack_cursor("a", "b", "c", "d")])
def test_a_token_of_another_shape_is_malformed(cursor: str) -> None:
    with pytest.raises(MalformedCursorError):
        decode_cursor(cursor, 3, _parts)


def test_a_token_that_is_not_utf8_is_malformed() -> None:
    with pytest.raises(MalformedCursorError):
        decode_cursor("_w", 1, _parts)


def test_parts_the_decoder_refuses_are_malformed() -> None:
    with pytest.raises(MalformedCursorError):
        decode_cursor(pack_cursor("x"), 1, int)


def test_a_malformed_cursor_is_bad_input_with_one_text() -> None:
    with pytest.raises(MalformedCursorError) as refused:
        decode_cursor("not a token!", 1, _parts)
    assert str(refused.value) == "'cursor' is malformed; use only a next_cursor a prior page returned"
    assert error_kind(refused.value) is ErrorKind.BAD_INPUT


def test_a_page_past_a_cursor_takes_the_first_items_after_it_and_names_the_next_cursor() -> None:
    ordered = [(position, f"item-{position}") for position in range(1, 6)]
    assert page_past(ordered, 2, None) == (["item-1", "item-2"], 2)
    assert page_past(ordered, 2, lambda position: position > 2) == (["item-3", "item-4"], 4)
    assert page_past(ordered, 2, lambda position: position > 4) == (["item-5"], None)
    assert page_past(ordered, 5, None) == ([f"item-{n}" for n in range(1, 6)], None)
