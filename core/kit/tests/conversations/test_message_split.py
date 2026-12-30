"""The split of a long text: ordered pieces within the width, nothing lost."""

from __future__ import annotations

import pytest

from tai42_kit.conversations.message_split import split_message


@pytest.mark.parametrize("text", ["", "hello", "x" * 40])
def test_a_text_that_fits_is_one_piece(text: str) -> None:
    assert split_message(text, 40) == [text]


def test_the_pieces_are_the_text_in_order_each_within_the_width() -> None:
    text = "word " * 100
    pieces = split_message(text, 40)
    assert all(0 < len(piece) <= 40 for piece in pieces)
    assert "".join(pieces) == text


@pytest.mark.parametrize(
    ("text", "pieces"),
    [
        ("aaa bbb ccc", ["aaa bbb", " ccc"]),
        ("aaa\nbbbbbbb", ["aaa", "\nbbbbbbb"]),
        ("a b\ncccccc", ["a b", "\ncccccc"]),
    ],
)
def test_a_piece_ends_at_the_last_break_of_its_window(text: str, pieces: list[str]) -> None:
    assert split_message(text, 8) == pieces


def test_an_unbreakable_run_is_cut_at_the_width() -> None:
    assert split_message("x" * 90, 40) == ["x" * 40, "x" * 40, "x" * 10]


@pytest.mark.parametrize("width", [0, -1])
def test_a_width_that_is_not_positive_is_refused(width: int) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        split_message("hi", width)
