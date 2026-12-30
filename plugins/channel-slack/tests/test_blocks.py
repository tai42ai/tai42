"""Slack block and mrkdwn rendering helpers: option enumeration, control-character
escaping, reply-value decoding, and OpenStreetMap URL formatting.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.channels import (
    OPTION_ID_MAX_CHARS,
    ChannelInputError,
    LinkOption,
    Option,
    OptionSection,
    ReplyOption,
)
from tai42_contract.interactions.models import (
    LocationElement,
    MediaItem,
    MediaKind,
)

from tai42_channel_slack.blocks import (
    _osm_url,
    build_flat_option_blocks,
    build_footer_block,
    build_location_block,
    build_media_blocks,
    build_section_blocks,
    decode_reply_value,
    encode_reply_value,
    location_text_line,
    mrkdwn_text,
    text_section,
)
from tai42_channel_slack.channel import _render_text
from tai42_channel_slack.form_blocks import slack_instant

from .conftest import (
    make_delivery,
)

pytestmark = pytest.mark.usefixtures("slack_env")


def test_render_text_select_enumerates_options():
    delivery = make_delivery(answer_format="select", options=["staging", "p" * 80])
    text = _render_text(delivery)
    assert f"Options: staging, {'p' * 80}" in text
    assert "Reply in this thread." in text
    assert slack_instant(delivery.timeout_at, delivery.time_zone) in text


@pytest.mark.parametrize(
    ("zone", "clock"), [("Asia/Jerusalem", "2026-07-01 14:00 IDT"), (None, "2026-07-01 11:00 UTC")]
)
def test_the_deadline_is_a_date_token_whose_fallback_is_the_questions_clock(zone, clock):
    delivery = make_delivery(answer_format="confirm", timeout_at=datetime(2026, 7, 1, 11, tzinfo=UTC), time_zone=zone)
    assert f"<!date^1782903600^{{date_short}} {{time}}|{clock}>" in _render_text(delivery)


def test_render_text_text_has_no_options_line():
    delivery = make_delivery(answer_format="text")
    text = _render_text(delivery)
    assert "Options:" not in text
    assert "Reply in this thread." in text


def test_link_caption_mrkdwn_control_chars_are_escaped_inside_the_link():
    # A caption carrying an mrkdwn control char must be escaped so the ``<url|caption>``
    # link stays intact — an unescaped ``>`` would close the link early and leak markup.
    media = [MediaItem(kind=MediaKind.LINK, url="https://docs.test/q", caption="Q3 > Q2")]
    blocks = build_media_blocks(media)
    assert blocks == [{"type": "section", "text": mrkdwn_text("<https://docs.test/q|Q3 &gt; Q2>")}]


def test_location_name_and_address_mrkdwn_control_chars_are_escaped():
    # An author-set place name with ``&`` and angle brackets is escaped in the mrkdwn
    # section, never rendered as markup.
    location = LocationElement(latitude=1.0, longitude=2.0, name="Joe & <b>Co</b>", address="A & B St")
    text = build_location_block(location)["text"]["text"]
    assert text.startswith("*Joe &amp; &lt;b&gt;Co&lt;/b&gt;*")
    assert "\nA &amp; B St\n" in text


def test_footer_mrkdwn_control_chars_are_escaped():
    # A footer carrying ``&`` and angle brackets renders as literal text in the context block.
    block = build_footer_block("Terms & <conditions>")
    assert block == {
        "type": "context",
        "elements": [mrkdwn_text("Terms &amp; &lt;conditions&gt;")],
    }


def test_section_title_mrkdwn_control_chars_are_escaped():
    # An author-set section title with ``&`` and angle brackets is escaped in its mrkdwn
    # header, never rendered as markup.
    sections = [OptionSection(title="Docs & <links>", rows=[ReplyOption(text="Open")])]
    blocks = build_section_blocks(sections)
    assert blocks[0] == {"type": "section", "text": mrkdwn_text("*Docs &amp; &lt;links&gt;*")}


def test_over_cap_link_option_degrades_to_mrkdwn_section_with_escaped_url():
    # An over-cap option group degrades to an mrkdwn section (not plain_text), so a link
    # option's ``<url|label>`` renders as a link and its ``&`` is url-escaped rather than
    # printed literally.
    options: list[Option] = [LinkOption(label="A" * 80, url="https://app.test/x?a=1&b=2")]
    blocks = build_flat_option_blocks(options)
    assert blocks == [{"type": "section", "text": mrkdwn_text(f"• <https://app.test/x?a=1&amp;b=2|{'A' * 80}>")}]


def test_decode_reply_value_clamps_an_oversized_forged_id():
    # A forged-signed oversized id must be dropped here (the text still bridges), so it can
    # never reach validate_entry_params to raise and 5xx-loop the webhook.
    oversized = "x" * (OPTION_ID_MAX_CHARS + 1)
    value = encode_reply_value("Yes", oversized)
    text, reply_id = decode_reply_value(value)
    assert (text, reply_id) == ("Yes", None)


def test_decode_reply_value_keeps_a_max_length_id():
    # An id exactly at the bound is legitimate and survives the round trip.
    at_max = "x" * OPTION_ID_MAX_CHARS
    text, reply_id = decode_reply_value(encode_reply_value("Yes", at_max))
    assert (text, reply_id) == ("Yes", at_max)


def test_osm_url_renders_near_zero_coordinate_as_plain_decimal():
    # A near-zero coordinate must render as a plain decimal, never scientific notation
    # (``1e-07``), which OpenStreetMap would not parse.
    url = _osm_url(0.0000001, -0.0000002)
    assert url == "https://www.openstreetmap.org/?mlat=0.0000001&mlon=-0.0000002#map=16/0.0000001/-0.0000002"


def test_osm_url_trims_trailing_zeros_on_short_coordinates():
    assert _osm_url(51.5, -0.12) == "https://www.openstreetmap.org/?mlat=51.5&mlon=-0.12#map=16/51.5/-0.12"


def _described(count: int) -> list[ReplyOption]:
    return [ReplyOption(text=f"Option {n}", description=f"What {n} does") for n in range(count)]


def _descriptions(blocks: list[dict[str, Any]]) -> list[list[str]]:
    return [[element["text"] for element in block["elements"]] for block in blocks if block["type"] == "context"]


def _in_tens(count: int) -> list[list[str]]:
    lines = [f"*Option {n}* — What {n} does" for n in range(count)]
    return [lines[start : start + 10] for start in range(0, count, 10)]


@pytest.mark.parametrize(("count", "blocks"), [(10, 1), (11, 2), (25, 3)])
def test_described_options_are_drawn_ten_to_a_context_block(count, blocks):
    drawn = build_flat_option_blocks([*_described(count)])
    assert [block["type"] for block in drawn] == ["context"] * blocks + ["actions"]
    assert _descriptions(drawn) == _in_tens(count)


def test_each_sections_described_rows_are_drawn_ten_to_a_context_block():
    drawn = build_section_blocks([OptionSection(title=title, rows=_described(12)) for title in ("One", "Two")])
    assert [block["type"] for block in drawn] == ["section", "context", "context", "actions"] * 2
    assert _descriptions(drawn) == _in_tens(12) * 2


def test_every_mrkdwn_object_is_verbatim():
    # Verbatim, a typed ``@here`` stays text wherever it is placed.
    typed = "@here see #general"
    options: list[Option] = [ReplyOption(text="Go", description=typed)]
    over_cap: list[Option] = [ReplyOption(text="A" * 80, description=typed)]
    blocks = [
        *text_section(typed),
        *build_flat_option_blocks(options),
        *build_flat_option_blocks(over_cap),
        *build_section_blocks([OptionSection(title=typed, rows=[ReplyOption(text="Go")])]),
        *build_media_blocks([MediaItem(kind=MediaKind.LINK, url="https://x.y/a", caption=typed)]),
        *build_media_blocks([MediaItem(kind=MediaKind.DOCUMENT, url="https://x.y/a.pdf", caption=typed)]),
        build_location_block(LocationElement(latitude=1.0, longitude=2.0, name=typed)),
        build_footer_block(typed),
    ]
    objects = [text for b in blocks for text in (b.get("elements", []) if b["type"] == "context" else [b.get("text")])]
    drawn = [text for text in objects if text is not None]
    assert len(drawn) == 8
    assert all(text["type"] == "mrkdwn" and text["verbatim"] is True and typed in text["text"] for text in drawn)


def test_a_buttons_label_shows_as_written():
    [actions] = build_flat_option_blocks([ReplyOption(text="R&D https://x.y/a")])
    assert actions["elements"][0]["text"] == {"type": "plain_text", "text": "R&D https://x.y/a"}


def test_an_address_in_an_authors_text_is_a_link_and_in_a_label_is_text():
    options: list[Option] = [
        ReplyOption(text="A" * 80, description="see https://x.y/d."),
        LinkOption(label="docs: https://x.y/docs", url="https://x.y/item"),
    ]
    [section] = build_flat_option_blocks(options)
    lines = section["text"]["text"].split("\n")
    assert lines == [f"• {'A' * 80} — see <https://x.y/d>.", "• <https://x.y/item|docs: https://x.y/docs>"]
    caption = MediaItem(kind=MediaKind.LINK, url="https://x.y/item", caption="docs: https://x.y/docs")
    assert build_media_blocks([caption])[0]["text"]["text"] == "<https://x.y/item|docs: https://x.y/docs>"
    assert build_footer_block("by https://x.y/f")["elements"][0]["text"] == "by <https://x.y/f>"


def test_a_locations_text_line_links_its_map():
    line = location_text_line(LocationElement(latitude=51.5, longitude=-0.12, name="A & B"))
    assert line == "A &amp; B — <https://www.openstreetmap.org/?mlat=51.5&amp;mlon=-0.12#map=16/51.5/-0.12>"


def _section_texts(text: str) -> list[str]:
    return [block["text"]["text"] for block in text_section(text)]


@pytest.mark.parametrize("text", ["", " \n "])
def test_a_blank_text_draws_no_section(text):
    assert text_section(text) == []


def test_a_text_at_the_cap_is_one_section():
    assert _section_texts("a" * 3000) == ["a" * 3000]


@pytest.mark.parametrize(
    ("text", "sections"),
    [
        # The last line break within the cap, before a later space.
        ("a\n" + "b" * 1500 + "\n" + "c " * 1000, ["a\n" + "b" * 1500, "c " * 1000]),
        # The last space, where no line break is within the cap.
        ("a " + "b" * 2000 + " " + "c" * 2000, ["a " + "b" * 2000, "c" * 2000]),
        # The cap itself, where neither is.
        ("a" * 7000, ["a" * 3000, "a" * 3000, "a" * 1000]),
        # A break standing right at the cap leaves a full section.
        ("a" * 3000 + "\n" + "b", ["a" * 3000, "b"]),
        # A line break opening the text leaves no empty section.
        ("\n" + "a" * 3001, ["a" * 3000, "a"]),
    ],
)
def test_a_long_text_is_split_at_its_last_break_within_the_cap(text, sections):
    assert _section_texts(text) == sections


@pytest.mark.parametrize(
    "code", ["&amp;", "<https://x.y/form>", "<https://x.y/form|the\nlong form>", "<!date^1^{time}|1 h>"]
)
def test_a_section_never_ends_inside_a_code(code):
    for lead in range(3000 - len(code), 3001):
        text = "a" * lead + code + "b" * 100
        sections = _section_texts(text)
        assert "".join(sections) == text
        assert sum(code in section for section in sections) == 1


def test_a_single_code_over_the_cap_is_refused():
    with pytest.raises(ChannelInputError, match="one link in it is over 3000 characters"):
        text_section("<https://x.y/" + "a" * 3000 + ">")


def test_the_longest_text_makes_at_most_27_sections():
    # Lines just over half the cap pair up nowhere.
    text = "\n".join(["a" * 1500] * 27)[:40000]
    assert len(_section_texts(text)) <= 27
