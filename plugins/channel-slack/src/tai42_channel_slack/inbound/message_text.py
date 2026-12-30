"""A Slack message's text, read out of Slack's encoding as the person typed it."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

# What a mention of a whole conversation reads as.
_BROADCASTS = {"!here": "@here", "!channel": "@channel", "!everyone": "@everyone"}

_ESCAPES = {"&amp;": "&", "&lt;": "<", "&gt;": ">"}
_ESCAPE = re.compile("|".join(_ESCAPES))

# The names Slack writes one standard emoji by, where it has several: its aliases.
_EMOJI_ALIASES = (
    ("+1", "thumbsup"),
    ("-1", "thumbsdown"),
    ("barely_sunny", "sun_behind_cloud"),
    ("bee", "honeybee"),
    ("boat", "sailboat"),
    ("book", "open_book"),
    ("boom", "collision"),
    ("car", "red_car"),
    ("cn", "flag-cn"),
    ("crossed_fingers", "hand_with_index_and_middle_fingers_crossed"),
    ("de", "flag-de"),
    ("dolphin", "flipper"),
    ("email", "envelope"),
    ("es", "flag-es"),
    ("exclamation", "heavy_exclamation_mark"),
    ("exploding_head", "shocked_face_with_exploding_head"),
    ("face_vomiting", "face_with_open_mouth_vomiting"),
    ("face_with_hand_over_mouth", "smiling_face_with_smiling_eyes_and_hand_covering_mouth"),
    ("face_with_raised_eyebrow", "face_with_one_eyebrow_raised"),
    ("face_with_symbols_on_mouth", "serious_face_with_symbols_covering_mouth"),
    ("facepunch", "punch"),
    ("feet", "paw_prints"),
    ("fr", "flag-fr"),
    ("fried_egg", "cooking"),
    ("gb", "uk", "flag-gb"),
    ("hand", "raised_hand"),
    ("hankey", "poop", "shit"),
    ("hocho", "knife"),
    ("it", "flag-it"),
    ("izakaya_lantern", "lantern"),
    ("jp", "flag-jp"),
    ("kr", "flag-kr"),
    ("ladybug", "lady_beetle"),
    ("laughing", "satisfied"),
    ("lightning", "lightning_cloud"),
    ("man_and_woman_holding_hands", "woman_and_man_holding_hands", "couple"),
    ("mans_shoe", "shoe"),
    ("medical_symbol", "staff_of_aesculapius"),
    ("memo", "pencil"),
    ("men-with-bunny-ears-partying", "man-with-bunny-ears-partying"),
    ("middle_finger", "reversed_hand_with_middle_finger_extended"),
    ("moon", "waxing_gibbous_moon"),
    ("mostly_sunny", "sun_small_cloud"),
    ("mrs_claus", "mother_christmas"),
    ("partly_sunny_rain", "sun_behind_rain_cloud"),
    ("phone", "telephone"),
    ("ru", "flag-ru"),
    ("runner", "running"),
    ("shirt", "tshirt"),
    ("shushing_face", "face_with_finger_covering_closed_lips"),
    ("star-struck", "grinning_face_with_star_eyes"),
    ("the_horns", "sign_of_the_horns"),
    ("tornado", "tornado_cloud"),
    ("two_men_holding_hands", "men_holding_hands"),
    ("two_women_holding_hands", "women_holding_hands"),
    ("us", "flag-us"),
    ("women-with-bunny-ears-partying", "woman-with-bunny-ears-partying"),
    ("zany_face", "grinning_face_with_one_large_and_one_small_eye"),
)
_EMOJI_NAMES: dict[str, tuple[str, ...]] = {name: names for names in _EMOJI_ALIASES for name in names}


def typed_text(event: Mapping[str, Any]) -> str | None:
    """The words of a message ``event``; ``None`` where its text is missing or blank."""
    text = event.get("text")
    if not isinstance(text, str):
        return None
    emojis = dict(_carried_emojis(event.get("blocks")))
    # A form is matched before a colon code, so an address that holds a code's letters stays whole; a longer code
    # before a shorter one, so an emoji in a skin tone is not read as the same emoji without.
    names = "|".join(map(re.escape, sorted(emojis, key=len, reverse=True)))
    codes = f"|:(?:{names}):" if emojis else ""
    read = re.sub(
        f"<([^<>]*)>{codes}",
        lambda found: _form_words(found[1]) if found[1] is not None else emojis[found[0][1:-1]],
        text,
    )
    typed = _ESCAPE.sub(lambda found: _ESCAPES[found[0]], read)
    return typed if typed.strip() else None


def _form_words(form: str) -> str:
    """The words of one ``<...>`` form, given without its brackets."""
    target, _, label = form.partition("|")
    if target.startswith("#"):
        return f"#{label or target[1:]}"
    if target.startswith(("@U", "@W")):
        return f"@{label or target[1:]}"
    if target in _BROADCASTS:
        return _BROADCASTS[target]
    if target.startswith("!"):
        # A user group's label carries its own "@", a date's is its fallback.
        return label or f"<{form}>"
    if not label or label in (target, target.removeprefix("http://"), target.removeprefix("https://")):
        return label or target
    if target.startswith("mailto:"):
        return label
    return f"{label} ({target})"


def _carried_emojis(node: object) -> Iterator[tuple[str, str]]:
    """Each emoji a message's blocks carry, under each of its codes less the outer colons, and the emoji.

    The codes are the element's name and, where Slack writes the emoji under other names, each of those, each with its
    skin tone.
    """
    if isinstance(node, list):
        for child in node:
            yield from _carried_emojis(child)
    elif isinstance(node, dict):
        if node.get("type") == "emoji" and node.get("unicode"):
            tone = f"::skin-tone-{node['skin_tone']}" if node.get("skin_tone") else ""
            emoji = "".join(chr(int(point, 16)) for point in node["unicode"].split("-"))
            for name in _EMOJI_NAMES.get(node["name"], (node["name"],)):
                yield name + tone, emoji
        yield from _carried_emojis(node.get("elements"))
