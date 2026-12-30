"""Soundness of the read analysis over the real jq: a program handed only what its analysis says it reads gives the
same results and errors as on the whole data, over generated programs, generated prelude defs and destructuring
patterns."""

import random

import pytest

from tai42_kit.utils.data.jq_reads import handed_variables, narrowed, parse
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first

from ._generated_programs import random_prelude, random_program
from ._on_the_cut import VARIABLE_NAMES, keeps_a_source_bounded, same_on_the_cut, same_on_the_field_cut

pytestmark = pytest.mark.usefixtures("empty_jq_library")


async def test_soundness_over_generated_programs() -> None:
    rng = random.Random(20261008)
    checked = 0
    bounded = 0
    while checked < 300:
        program = random_program(rng, 4, ())
        try:
            await compile_check(program, variables=VARIABLE_NAMES)
        except ValueError:
            continue
        checked += 1
        reads = parse(program).analyse()
        if not keeps_a_source_bounded(reads):
            continue
        bounded += 1
        assert await same_on_the_cut(program, "", reads), program
    # The property must be exercised: most generated programs keep at least one source bounded.
    assert bounded >= 100


async def test_soundness_over_generated_programs_calling_generated_prelude_defs() -> None:
    rng = random.Random(20261009)
    checked = 0
    bounded = 0
    while checked < 300:
        prelude, calls = random_prelude(rng)
        program = f"({random_program(rng, 2, ())}) | {rng.choice(calls)}"
        try:
            await compile_check(program, prelude=prelude, variables=VARIABLE_NAMES)
        except ValueError:
            continue
        checked += 1
        reads = parse(program, prelude).analyse()
        if not keeps_a_source_bounded(reads):
            continue
        bounded += 1
        assert await same_on_the_cut(program, prelude, reads), (prelude, program)
    assert bounded >= 50


_DESTRUCTURING_PROGRAMS = (
    ".left.a as [$x, $y] | $x.p, $y.q",
    ".info as {a: $x, b: $y} | $x.p, $y",
    ".info as {$a, $b} | $a.p, $b",
    '. as {"meta": $m} | $m.p',
    '.meta as {"\\(.p)": $v} | $v',
    ".right as {(.f.q): $v} | $v",
    ". as {$info: {a: $x}} | $info.b, $x.p",
    ". as {left: {a: [$first, {p: $p}]}} | $first.q, $p",
    ".info as {a: $x, b: $x} | $x.p",
    ".left.a as [$x, $x] | $x.q",
    '"b" as $k | .info as {a: $k, ($k): $v} | $v, $k.p',
    "$y as {s: {f: $f}, r: {f: [$g]}} | $f, $g",
    ".info as {($x.q[0] | tostring): $v} | $v",
    ".end, .left.c as [$c] | $c",
    "reduce .left.a[] as {p: $p} (0; . + $p)",
    "foreach .left.b[] as {p: $p, q: [$q]} (0; . + $p; [$q, .])",
    ".left as {a: [{q: $q}], d: [$d]} | [$q, $d]",
    ".meta as [$x] | $x",
)


async def test_soundness_over_destructuring_programs() -> None:
    bounded = 0
    for program in _DESTRUCTURING_PROGRAMS:
        await compile_check(program, variables=VARIABLE_NAMES)
        reads = parse(program).analyse()
        assert reads.fallback_reason is None, program
        if keeps_a_source_bounded(reads):
            bounded += 1
            assert await same_on_the_cut(program, "", reads), program
    assert bounded == len(_DESTRUCTURING_PROGRAMS)


# Programs whose reads hang on jq's grammar of ``as``, on what ``empty`` and ``error`` take from their input, or on
# what an assignment reads of its path.
_FIELD_CUT_PROGRAMS = (
    ".left // .right as $x | $x.c",
    ".left + .right as $x | $x.a",
    "[.left.a[0] // .right.a as $x | $x.p]",
    "try .left as $x | $x.c",
    ".left, .right as $x | $x.c",
    ".left.c == .right.c as $x | [$x]",
    "-.left.a[0].p as $x | $x",
    "reduce .left.a[] + {} as $x (0; . + $x.p)",
    ".left | empty",
    "[.left.a[] | select(.q) // empty]",
    '.left | error("fixed")',
    ".left | error(.c)",
    '.right | try error("fixed") catch .',
    ".right | try error(.a) catch .",
    ".right | try error catch .",
    ".right | try error(null) catch .",
    ".left.zz // error",
    ".right | .zz // error",
    '.right | if .c then .b else error("fixed") end',
    ".right | if .c then .b else error(.f) end",
    "(.left | error)?",
    '(.left | error("fixed"))?',
    ".left | try (error({k: .c})) catch .k",
    'def f: error("fixed"); .left | (try f catch .), (try f catch .)',
    "def f: error(.a); .right | (try f catch .), (.f | try f catch .)",
    "def f: error; .right | try f catch .a",
    "def f(g): try g catch .; .right | f(error(.b)), f(empty), f(.a | error)",
    "[.left.a[] | if .q then .p else empty end]",
    '.left | error("fixed")?, .c',
    "def r($n): if $n > 2 then .right.a.p else (.right.zz // r($n + 1)) end; r(0)",
    'def w: if type == "object" and has("a") then .a | w else . end; .right | w',
    'def w: if type == "array" then .[0] | w elif type == "object" then .p else . end; .left.a | w',
    'def a: def b: if type == "array" then .[0] | a else .q end; b; .left.b | a',
    'def m(g): if type == "array" then .[0] | m(g) else g end; .left.a | m(.q)',
    'def m(g): if type == "array" then .[0] | m(g | .p) else g end; .left.b | m(.)',
    ".right as $o | .left | def f($n): if $n > 1 then $o else (f($n + 1) | .a) end; f(0)",
    'def f($k): if $k == "a" then .right else (f("a") | .[$k]) end; f("f"), f("a")',
    ".left.a = 1 | .left.b",
    ".left | (.a | .b) = 1 | .c",
    ".left | (.a, .b) = 1 | .c",
    ".left | (if .c then .a else .b end) = 1 | .d",
    ".left | (.a // .b) = 1 | .c",
    ".left | .a[0] = 1 | .c",
    ".left | .a? = 1 | .c",
    ".left | .a.p = 1 | .c",
    ".left | .a = .b | .c",
    ".left | .a = 1 | .[]",
    ".left | .a = 1 | keys",
    ".left | .zz = 1 | tojson",
    ".left | .a |= 1 | .c",
    ".left | .a //= 1 | .c",
    ".left | (.a as $v | .b) = 1 | .c",
    ".left | def s(p): p = 1; s(.a) | .c",
    ".left | def g(p): (if p then .a else .b end) = 1; g(g(.c) | .d) | .e",
    # A value below a source used as more than the entry a longer path steps to.
    ".info.a | type",
    ".info.a == {}",
    ".info.a == .right.a",
    ".info.a | if . then 1 else 2 end",
    ".info.a // 1",
    "[.info.a.p, .info.a]",
    ".info | {k: .a} | .k",
    ".info | {k: .a} | .k.p",
    '.info.a | has("p")',
    ".info.a | length",
    ".info.a[]?",
    ".info.a | to_entries",
    ".info | (.a.p, .b)",
    ".info | try error(.a) catch .p",
    ".info.a as $o | $o.p, ($o | keys)",
    ".info as $o | $o | .a = 1 | .b",
    ".info.a.p = 1 | .info.a",
    "del(.info.a.p) | .info",
    "[.info | paths]",
    ".info.a | tojson",
    '.info["a", "b"]',
    '("a", "b") as $k | .info[$k]',
    ".info.a + {z: 1}",
    ".info.a | . as {p: $v} | $v",
    "$y.s.f, ($y.r | keys)",
)


async def test_soundness_on_each_field_cut() -> None:
    for program in _FIELD_CUT_PROGRAMS:
        await compile_check(program, variables=VARIABLE_NAMES)
        reads = parse(program).analyse(("left", "right", "info"))
        assert reads.fallback_reason is None, program
        assert await same_on_the_field_cut(program, reads), program


async def test_a_call_inside_a_recursion_answers_the_same_on_what_the_program_reads() -> None:
    # ``dflt(leaf)`` is read inside ``leaf``, before all that ``leaf`` may yield is known. That it may yield ``null``,
    # and the default be the answer, shows only once ``leaf`` is read again.
    program = (
        "def dflt(g): if g then g else $t end;"
        " def leaf: if .kid then (.kid | dflt(leaf)) else .v end;"
        " (.left + .right) | leaf"
    )
    data = {"left": {"kid": {"v": None}}, "right": {"z": 1}}
    variables = {"t": {"name": "the default"}}
    reads = parse(program).analyse(("left", "right"))
    assert reads.fallback_reason is None
    cut = {name: narrowed(value, reads.fields[name]) for name, value in data.items()}
    whole = await run_jq_first(program, data, variables=variables)
    assert whole == {"name": "the default"}
    assert await run_jq_first(program, cut, variables=handed_variables(variables, reads)) == whole
