"""Soundness of the read analysis over the real jq: a program handed only what its analysis says it reads gives the
same results and errors as on the whole data, over generated programs and generated prelude defs."""

import random

import pytest

pytest.importorskip("jq")

from tai42_kit.utils.data.jq_reads import DocumentTyping, ReadSet, handed_variables, narrowed, parse
from tai42_kit.utils.data.jq_util import compile_check, run_jq_bounded

_DATA = {
    "meta": {"p": "text", "n": 4},
    "info": {"a": {"p": 10}, "b": "y"},
    "left": {
        "a": [{"p": 1, "q": "x"}, {"p": 2}],
        "b": [{"p": 2, "q": ["y", "z"]}],
        "c": ["text"],
        "d": [3],
        "e": [None],
    },
    "right": {"a": {"p": 5}, "b": [1, 2, 3], "c": False, "f": {"q": "w"}},
    "end": None,
}
_VARIABLES = {"x": {"p": 7, "q": [1]}, "y": {"s": {"f": 1}, "r": {"f": [2]}}}
_VARIABLE_NAMES = ("x", "y")
# More values than any generated program emits, so a comparison of two runs sees every value.
_EMIT_LIMIT = 10_000
_KEYS = ("a", "b", "c", "d", "e", "f", "zz")


def _gen(rng: random.Random, depth: int, bound: tuple[str, ...]) -> str:
    """A random program of the analysed subset over the fixture (and a few forms outside it)."""
    key = rng.choice(_KEYS)
    leaves = [
        f".left.{key}",
        f'.left."{key}"',
        f'.left["{key}"]',
        f".right.{key}",
        ".meta.p",
        ".info.a",
        ".left",
        ".right",
        ".",
        "$x",
        "$y.s",
        ".meta | keys",
        ".info[]",
        "$y.t",
        "$y | keys",
        "$y[]",
        "$y[$x.p]",
        "($y | .s)",
        "1",
        '"s"',
        "null",
        f'getpath(["left","{key}"])',
        "..",
        ".left[]",
        ".left | keys",
    ]
    leaves.extend(f"${name}" for name in bound)
    if depth <= 0 or rng.random() < 0.25:
        return rng.choice(leaves)

    def sub(more: tuple[str, ...] = ()) -> str:
        return _gen(rng, depth - 1, bound + more)

    forms = [
        lambda: f"{sub()} | {sub()}",
        lambda: f"{sub()}, {sub()}",
        lambda: f"({sub()} // {sub()})",
        lambda: f"({sub()} + {sub()})",
        lambda: f"({sub()} == {sub()})",
        lambda: f"({sub()} and {sub()})",
        lambda: f"[{sub()}]",
        lambda: f"{{k: {sub()}}}",
        lambda: f"{{{rng.choice(_KEYS)}}}",
        lambda: "{left}",
        lambda: f"if {sub()} then {sub()} else {sub()} end",
        lambda: f"if {sub()} then {sub()} end",
        lambda: f"try {sub()} catch .",
        lambda: f"(try ({sub()}))",
        lambda: f"({sub()}) as $v{depth} | {sub((f'v{depth}',))}",
        lambda: f"reduce ({sub()}) as $r{depth} (0; . + 1)",
        lambda: f"reduce ({sub()}) as $r{depth} ({sub()}; .)",
        lambda: f"foreach ({sub()}) as $f{depth} (0; . + 1; [$f{depth}, .])",
        lambda: f"({sub()})?",
        lambda: f'"t\\({sub()})"',
        lambda: f"({sub()} | length)",
        lambda: f"({sub()} | tostring)",
        lambda: f"({sub()} | type)",
        lambda: f"({sub()} | tojson)",
        lambda: f"[{sub()} | .. ]",
        lambda: f"({sub()}).{rng.choice(_KEYS)}",
        lambda: f'({sub()})["{rng.choice(_KEYS)}"]',
        lambda: f"({sub()}) | .p",
        lambda: f"({sub()})[0]",
        lambda: f"({sub()} | keys)",
        lambda: f"[({sub()})[]?]",
        lambda: f"({sub()} | to_entries)",
        lambda: f"select({sub()})",
        lambda: f"(-({sub()}))",
        lambda: f".left | .{rng.choice(_KEYS)}, .{rng.choice(_KEYS)}",
        lambda: f"def g: {sub()}; g",
        lambda: f"(.left.{rng.choice(_KEYS)} |= 1)",
        lambda: f"({sub()} != {sub()})",
        lambda: f"(.left.{rng.choice(_KEYS)} = ({sub()}))",
        lambda: f"(({sub()}) | .{rng.choice(_KEYS)} |= ({sub()}))",
        lambda: f"(.{rng.choice(_KEYS)} += ({sub()}))",
        lambda: f'(if (.left.{rng.choice(_KEYS)} | type) == "array" then {sub()} else {sub()} end)',
        lambda: f'(.left.{rng.choice(_KEYS)} | if type != "array" then {sub()} else .[-1] end)',
    ]
    return rng.choice(forms)()


def _gen_prelude(rng: random.Random) -> tuple[str, list[str]]:
    """A prelude of generated defs (each may call the ones before it) and the calls a program can make to them."""
    defs: list[str] = []
    calls: list[str] = []
    for index in range(rng.randint(1, 3)):
        body = _gen(rng, 3, ())
        if calls and rng.random() < 0.5:
            body = f"({body}) | {rng.choice(calls)}"
        if rng.random() < 0.5:
            defs.append(f"def pd{index}: {body};")
            calls.append(f"pd{index}")
        else:
            defs.append(f"def pd{index}($p): $p as $q | {body};")
            calls.append(f"pd{index}(.left.{rng.choice(_KEYS)})")
    return "\n".join(defs) + "\n", calls


def _bounded(reads: ReadSet) -> bool:
    sources = (*reads.variables.values(), *filter(None, (reads.document,)))
    return reads.fallback_reason is None and not all(source.whole for source in sources)


async def _run(program: str, data: object, prelude: str, variables: dict) -> tuple[str, object]:
    try:
        return "ok", await run_jq_bounded(program, data, _EMIT_LIMIT, prelude=prelude, variables=variables)
    except ValueError as exc:
        return "error", str(exc)


async def _same_on_the_cut(program: str, prelude: str, reads: ReadSet) -> bool:
    """The program's results and errors on what it is handed equal those on the whole data and variables."""
    cut = await _run(program, narrowed(_DATA, reads.document), prelude, handed_variables(_VARIABLES, reads))
    return cut == await _run(program, _DATA, prelude, _VARIABLES)


async def test_soundness_over_generated_programs() -> None:
    rng = random.Random(20261008)
    checked = 0
    bounded = 0
    while checked < 300:
        program = _gen(rng, 4, ())
        try:
            await compile_check(program, variables=_VARIABLE_NAMES)
        except ValueError:
            continue
        checked += 1
        reads = parse(program).analyse(DocumentTyping()).reads
        if not _bounded(reads):
            continue
        bounded += 1
        assert await _same_on_the_cut(program, "", reads), program
    # The property must be exercised: most generated programs keep at least one source bounded.
    assert bounded >= 100


async def test_soundness_over_generated_programs_calling_generated_prelude_defs() -> None:
    rng = random.Random(20261009)
    checked = 0
    bounded = 0
    while checked < 300:
        prelude, calls = _gen_prelude(rng)
        program = f"({_gen(rng, 2, ())}) | {rng.choice(calls)}"
        try:
            await compile_check(program, prelude=prelude, variables=_VARIABLE_NAMES)
        except ValueError:
            continue
        checked += 1
        reads = parse(program, prelude).analyse(DocumentTyping()).reads
        if not _bounded(reads):
            continue
        bounded += 1
        assert await _same_on_the_cut(program, prelude, reads), (prelude, program)
    assert bounded >= 50
