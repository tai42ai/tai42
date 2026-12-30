"""The standalone pages' style: the themed one is the centred one, with both colour schemes declared."""

from __future__ import annotations

from tai42_kit.page_style import CENTERED_PAGE_STYLE, THEMED_PAGE_STYLE


def test_the_themed_style_is_the_centred_one_in_both_colour_schemes() -> None:
    assert THEMED_PAGE_STYLE.endswith(CENTERED_PAGE_STYLE)
    assert THEMED_PAGE_STYLE.removesuffix(CENTERED_PAGE_STYLE) == ":root{color-scheme:light dark}"


def test_the_styles_stand_inside_a_style_element() -> None:
    assert "<" not in THEMED_PAGE_STYLE
    assert THEMED_PAGE_STYLE.count("{") == THEMED_PAGE_STYLE.count("}")
