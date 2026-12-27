"""The calls a def makes that it does not bind itself."""

import time

import pytest

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.free_calls import free_calls
from tai42_kit.utils.data.jq_reads.prelude_defs import prelude_definitions
from tai42_kit.utils.data.jq_reads.tokens import tokenize


def _calls(text: str) -> frozenset[str]:
    (definition,) = prelude_definitions(tokenize(text))
    return free_calls(definition.definition)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("def a: b | c(.; .);", {"b/0", "c/2"}, id="calls-by-name-and-arity"),
        pytest.param("def a(f): f | a(f);", set(), id="params-and-itself-are-bound"),
        pytest.param("def a: def b: c; b;", {"c/0"}, id="inner-defs-are-bound"),
        pytest.param("def a: select(. > 0);", {"select/1"}, id="a-builtin-is-a-call"),
        pytest.param("def a: a(1);", {"a/1"}, id="another-arity-of-itself"),
        pytest.param('def a: "\\(b)" | @base64;', {"b/0"}, id="interpolations-and-no-formats"),
        pytest.param(
            'def a(f): def b: c; "\\(f | b | a(1) | def d: b; d) \\(d)";',
            {"c/0", "d/0"},
            id="an-interpolation-is-bound-as-its-string",
        ),
        pytest.param("def a: def b(f): f; b(f);", {"f/0"}, id="a-param-ends-with-its-body"),
        pytest.param("def a: (def b: 1; def b: 2; b) | b;", {"b/0"}, id="a-name-bound-twice-ends-with-its-group"),
        pytest.param("def a($v): $v + v;", set(), id="a-value-param-binds-its-name-too"),
        pytest.param("def a: (def b: 1; b) | b;", {"b/0"}, id="an-inner-def-ends-with-its-group"),
        pytest.param("def a: f(def b: 1; b; b);", {"f/2", "b/0"}, id="an-inner-def-ends-with-its-argument"),
        pytest.param(
            "def a: if c then def b: 1; b else b end;", {"c/0", "b/0"}, id="an-inner-def-ends-with-its-branch"
        ),
        pytest.param('def a: {b: c, if: d, (e): f, $v, "\\(g)": 1};', {"c/0", "d/0", "e/0", "f/0", "g/0"}, id="keys"),
        pytest.param('def a: {@base64 "\\(b)": c, @json "d"};', {"b/0", "c/0"}, id="format-string-keys"),
        pytest.param("def a: .[b:c] | .[d];", {"b/0", "c/0", "d/0"}, id="slices-and-indexes"),
        pytest.param("def a: true, false, null;", set(), id="literals-are-no-calls"),
        pytest.param(
            "def a: true(1), null(.; .);", {"true/1", "null/2"}, id="a-literals-name-with-arguments-is-a-call"
        ),
        pytest.param("def a: label $out | b | break $out;", {"b/0"}, id="label-and-break"),
        pytest.param("def a: . as [$x] ?// {k: $x} | b($x);", {"b/1"}, id="destructuring-alternatives"),
        pytest.param("def a: input, [inputs];", {"input/0", "inputs/0"}, id="input-builtins"),
        pytest.param('def a: .["x\ty"] | b;', {"b/0"}, id="a-raw-tab-in-an-index-string"),
        pytest.param(
            "def a: reduce .[] as {k: $x} (0; . + b) | foreach .[] as $y (0; c; d);", {"b/0", "c/0", "d/0"}, id="folds"
        ),
    ],
)
def test_a_def_calls_what_it_does_not_bind(text: str, expected: set[str]) -> None:
    assert _calls(text) == expected


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("def a: lib::b;", "a module reference '::'", id="module-reference"),
        pytest.param("def a: 1 then 2;", "an unexpected 'then'", id="a-stray-keyword"),
        pytest.param("def a: {@base64: 1};", "an unexpected ':'", id="a-format-key-with-no-string"),
    ],
)
def test_a_def_naming_a_module_or_unbalanced_is_refused(text: str, reason: str) -> None:
    with pytest.raises(UnboundedProgramError) as excinfo:
        _calls(text)
    assert excinfo.value.reason == reason


def test_a_program_of_many_defs_is_read_in_time_linear_in_them() -> None:
    def seconds(defs: int) -> float:
        tokens = tokenize("".join(f"def g{n}: .a{n};\n" for n in range(defs)) + "g1")
        times = []
        for _ in range(3):
            started = time.process_time()
            assert free_calls(tokens) == frozenset()
            times.append(time.process_time() - started)
        return min(times)

    # Four times the defs: about 4 times the time when linear, at least 16 when quadratic.
    assert seconds(8000) < 8 * seconds(2000)
