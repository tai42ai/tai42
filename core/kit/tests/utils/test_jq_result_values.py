"""What a jq program's result values are in Python: every integer digit kept, and each other value as jq has it."""

import json
import sys
from typing import Any

import pytest

from tai42_kit.utils.data.jq_errors import JqEvaluationError
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_util import run_jq_bounded, run_jq_first
from tai42_kit.utils.data.jq_worker import JqProgram, compile_and_evaluate_job, envelope

pytestmark = pytest.mark.usefixtures("empty_jq_library")

_PAST_DOUBLE = [9007199254740993, -9007199254740993, 12345678901234567890123, 2**300 + 1]


def _evaluate(expression: str, data: Any = None, count: int = 1) -> list[Any]:
    """Every value ``expression`` emits, up to ``count``, from the job a worker runs."""
    return compile_and_evaluate_job(
        NO_LIBRARY, expression, JqProgram(expression, "", ()), json.dumps(envelope(data, None, count))
    )[0]


def _typed(value: Any) -> tuple[str, Any]:
    return type(value).__name__, value


class TestIntegers:
    @pytest.mark.parametrize("number", _PAST_DOUBLE)
    @pytest.mark.parametrize(
        ("expression", "data", "expected"),
        [
            (".", lambda n: {"id": n}, lambda n: {"id": n}),
            (".n = 1", lambda n: {"id": n}, lambda n: {"id": n, "n": 1}),
            (".moved = .id | del(.id)", lambda n: {"id": n}, lambda n: {"moved": n}),
            (".a[0].b", lambda n: {"a": [{"b": [n, {"c": n}]}]}, lambda n: [n, {"c": n}]),
        ],
        ids=["untouched", "beside_a_new_field", "moved", "nested"],
    )
    async def test_an_integer_no_arithmetic_touches_keeps_every_digit(self, number, expression, data, expected):
        assert await run_jq_first(expression, data(number)) == expected(number)

    @pytest.mark.parametrize("number", _PAST_DOUBLE)
    async def test_an_integer_in_a_variable_keeps_every_digit(self, number):
        assert await run_jq_first("{id: $id}", None, variables={"id": number}) == {"id": number}

    async def test_every_value_of_a_bounded_run_keeps_its_digits(self):
        assert await run_jq_bounded(".[]", _PAST_DOUBLE, limit=10) == _PAST_DOUBLE

    def test_an_integer_arithmetic_computes_is_the_double_jq_prints(self):
        assert _evaluate(".[0] + 0, .[1] * 2", [9007199254740993, 2**59], 2) == [9007199254740992, 1152921504606847000]

    def test_an_integer_python_will_not_read_is_an_evaluation_error(self):
        digits = sys.get_int_max_str_digits() + 1
        with pytest.raises(JqEvaluationError, match="cannot be read"):
            _evaluate(f'"9" * {digits} | fromjson')


class TestOtherNumbers:
    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("1.0", 1),
            ("-0.0", 0),
            ("10.50", 10.5),
            ("1e23", 99999999999999991611392),
            ("1e15 * 10", 10**16),
            ("0.1 + 0.2", 0.1 + 0.2),
            ("5e-324", 5e-324),
            ("infinite", sys.float_info.max),
            ("-infinite", -sys.float_info.max),
            ("1e1000", sys.float_info.max),
            ("nan", None),
        ],
    )
    def test_a_number_is_an_int_when_integral_else_a_float(self, expression, expected):
        [value] = _evaluate(expression)
        assert _typed(value) == _typed(expected)


class TestOtherValues:
    def test_each_kind_of_value_is_its_python_value(self):
        data = {"b": None, "a": [True, False, "", {}, []], "text": '\x00\x1f\x7f\u2028é\U0001f600"\\/'}
        [value] = _evaluate(".", data)
        assert value == data
        assert list(value) == list(data)

    def test_a_string_of_json_text_stays_a_string(self):
        assert _evaluate(".", "[1, 2]") == ["[1, 2]"]

    def test_an_author_def_named_tojson_is_the_authors_alone(self):
        assert _evaluate('def tojson: "mine"; {a: 1}, tojson', None, 2) == [{"a": 1}, "mine"]


class TestDepth:
    @pytest.mark.parametrize("levels", [10_001, 12_000])
    def test_a_value_nested_past_what_jq_prints_is_an_evaluation_error(self, levels):
        with pytest.raises(JqEvaluationError, match="cannot be read"):
            _evaluate(f"reduce range({levels}) as $i (1; [.])")

    def test_a_deeply_nested_value_is_whole(self):
        [value] = _evaluate("reduce range(5000) as $i (1; [.])")
        levels = 0
        while isinstance(value, list):
            [value] = value
            levels += 1
        assert (levels, value) == (5000, 1)
