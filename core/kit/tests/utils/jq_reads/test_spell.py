"""The jq text of a token run: jq reads it as the program the tokens came from."""

import pytest

pytest.importorskip("jq")

import jq

from tai42_kit.utils.data.jq_reads.tokens import spell, tokenize


@pytest.mark.parametrize(
    "program",
    [
        pytest.param('.a.b | {"k": $x, n: .["q"]} | @base64', id="fields-variables-formats"),
        pytest.param('"a \\(.a | "in \\(.b)") z" | ascii_downcase', id="nested-interpolation"),
        pytest.param('"tab\\there \\"quoted\\" \\\\ slash"', id="escapes"),
        pytest.param("reduce .[] as $v (0; . + $v) | . as [$h] ?// $h | $h", id="reduce-and-alternatives"),
        pytest.param("[.[] | select(. > 1.5e2)] | length", id="numbers"),
    ],
)
def test_the_spelled_text_is_the_same_program(program: str) -> None:
    data = {"a": "X", "b": "Y"}
    spelled = spell(tokenize(program))
    try:
        expected = jq.compile(program, args={"x": 1}).input_value(data).all()
    except ValueError:
        expected = None
    try:
        got = jq.compile(spelled, args={"x": 1}).input_value(data).all()
    except ValueError:
        got = None
    assert got == expected


def test_renames_rename_a_call_with_arguments_only() -> None:
    spelled = spell(tokenize('f(1) | f | .f | $f | "f(\\(f(2)))"'), {"f": "g"})
    assert spelled == 'g ( 1 ) | f | .f | $f | "f(\\(g ( 2 )))"'
