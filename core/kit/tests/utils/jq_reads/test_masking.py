"""The jq string-literal masker: each literal becomes an indexed NUL token, each comment is dropped."""

import pytest

from tai42_kit.utils.data.jq_reads.masking import MaskedJq, mask_jq_string_literals

CASES = [
    ("", "", ()),
    (".a == 1", ".a == 1", ()),
    ('.a == "x"', ".a == \x00S0\x00", ('"x"',)),
    ('"a" + "b" | . == "c"', "\x00S0\x00 + \x00S1\x00 | . == \x00S2\x00", ('"a"', '"b"', '"c"')),
    ('"esc \\" quote" == .x', "\x00S0\x00 == .x", ('"esc \\" quote"',)),
    ('"back\\\\slash" | .y', "\x00S0\x00 | .y", ('"back\\\\slash"',)),
    ('"interp \\(.a) tail" == .b', "\x00S0\x00 == .b", ('"interp \\(.a) tail"',)),
    ('"nested \\("in \\("deep") x" + ")") end" | .c', "\x00S0\x00 | .c", ('"nested \\("in \\("deep") x" + ")") end"',)),
    ('"paren in interp \\( (1 + (2)) ) z"', "\x00S0\x00", ('"paren in interp \\( (1 + (2)) ) z"',)),
    ('"hash # in string" # trailing comment == 1\n.d', "\x00S0\x00 \n.d", ('"hash # in string"',)),
    ("# whole line comment\n.e == 2", "\n.e == 2", ()),
    (".f # comment at eof", ".f ", ()),
    ('"unterminated', "\x00S0\x00", ('"unterminated',)),
    ('"unterminated with escape \\', "\x00S0\x00", ('"unterminated with escape \\',)),
    ('"unterminated interp \\(.a', "\x00S0\x00", ('"unterminated interp \\(.a',)),
    ('"interp with string \\(")") still" | .g', "\x00S0\x00 | .g", ('"interp with string \\(")") still"',)),
    ("line1\r\n# c\r\n.h", "line1\r\n\n.h", ()),
    ('.u == "é ünï" # ç', ".u == \x00S0\x00 ", ('"é ünï"',)),
    ("\x00S0\x00 == .literal_nul", "\x00S0\x00 == .literal_nul", ()),
    (
        '{"k": .v, "w": "z"} | ."quoted key"',
        "{\x00S0\x00: .v, \x00S1\x00: \x00S2\x00} | .\x00S3\x00",
        ('"k"', '"w"', '"z"', '"quoted key"'),
    ),
    ('"a"#c\n"b"', "\x00S0\x00\n\x00S1\x00", ('"a"', '"b"')),
    ('"\\(\\(1))"', "\x00S0\x00", ('"\\(\\(1))"',)),
    ('"\\(1 # c\n)" == .x', "\x00S0\x00 == .x", ('"\\(1 # c\n)"',)),
]


@pytest.mark.parametrize(("text", "masked", "literals"), CASES)
def test_masks_literals_and_drops_comments(text: str, masked: str, literals: tuple[str, ...]) -> None:
    assert mask_jq_string_literals(text) == MaskedJq(masked, literals)
