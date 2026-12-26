"""A jq library of a real one's size and shape, and the programs of a real caller over it, generated from a seed.

Every def's name also stands in the programs as a field name and as a word of a string, where it is no call.
"""

import random
from dataclasses import dataclass
from typing import Final

_DEFS: Final = 3500
_FILES: Final = 60
_PROGRAMS: Final = 200
# Every such def calls the one before it, so the last of them reaches about a thousand defs; the others reach a few.
_BACKBONE: Final = 16
_WINDOW: Final = 8

_BUILTINS: Final = (
    "ascii_downcase", "tostring", "tojson", "length", "keys", "to_entries", "add", "flatten", "unique", "sort",
    'splits("-")', 'test("a")', 'sub("a"; "b")', 'gsub("a"; "b")', 'ltrimstr("x")', 'join(",")', "map(.)",
    "select(. != null)", "with_entries(.)", "group_by(.)", "min_by(.)", "walk(.)", "todate", 'getpath(["a"])',
    "del(.a)", "implode", 'capture("(?<a>a)")', 'scan("a")', "limit(1; .[])", "until(. > 3; . + 1)", "range(3)",
    "combinations", "isempty(.[])", "tostream",
)  # fmt: skip


@dataclass(frozen=True)
class SizedProgram:
    """A program over the library, and the numbers of the defs it reaches by its calls."""

    text: str
    reached: frozenset[int]


@dataclass(frozen=True)
class SizedLibrary:
    """The library's files and the programs that call it."""

    files: dict[str, str]
    programs: tuple[SizedProgram, ...]
    deepest: SizedProgram
    """The program calling the def that reaches the most defs."""


def library_files(broken: int | None = None) -> dict[str, str]:
    """The library's files; the def numbered ``broken`` calls a name nothing defines."""
    return _files(_callees(), broken)


def sized_library() -> SizedLibrary:
    """The library with the programs that call it."""
    callees = _callees()
    reach = _reach(callees)
    rng = random.Random(11)
    leaves = [i for i in range(_DEFS) if i % _BACKBONE]
    programs = tuple(_program(rng, rng.sample(leaves, rng.randint(1, 5)), reach) for _ in range(_PROGRAMS))
    last = max(range(_DEFS), key=lambda i: len(reach[i]))
    return SizedLibrary(_files(callees, None), programs, SizedProgram(_call(last), reach[last]))


def def_name(number: int) -> str:
    """The name of the def numbered ``number``."""
    return f"f{number}"


def _callees() -> list[list[int]]:
    """The earlier defs each def calls: none to four."""
    rng = random.Random(7)
    callees: list[list[int]] = []
    for i in range(_DEFS):
        near = [j for j in range(max(0, i - _WINDOW), i) if j % _BACKBONE]
        called: set[int] = set()
        if i % _BACKBONE == 0:
            called.update([i - _BACKBONE] if i else [])
            called.update(rng.sample(near, min(len(near), 1)))
        elif rng.random() < 0.5:
            called.update(rng.sample(near, min(len(near), rng.choice((1, 1, 1, 1, 2, 4)))))
        callees.append(sorted(called))
    return callees


def _reach(callees: list[list[int]]) -> list[frozenset[int]]:
    """Each def with every def it reaches."""
    reach: list[frozenset[int]] = []
    for i, called in enumerate(callees):
        reach.append(frozenset({i}).union(*(reach[j] for j in called)))
    return reach


def _takes_argument(number: int) -> bool:
    return number % 5 == 0


def _call(number: int) -> str:
    return f"{def_name(number)}(.)" if _takes_argument(number) else def_name(number)


def _files(callees: list[list[int]], broken: int | None) -> dict[str, str]:
    rng = random.Random(13)
    files: list[list[str]] = [[] for _ in range(_FILES)]
    for i, called in enumerate(callees):
        steps = [*map(_call, called), *rng.sample(_BUILTINS, 2), *(["missing_function"] if i == broken else [])]
        body = " | ".join(steps)
        head, use = (f"{def_name(i)}(p)", " | p") if _takes_argument(i) else (def_name(i), "")
        files[i % _FILES].append(
            f"def {head}:\n  .k{i} as $v\n  | if $v == null then {body}\n    else [$v, ({body})] end{use};"
        )
    return {f"lib/m{n:02}.jq": "\n".join(rows) for n, rows in enumerate(files)}


def _program(rng: random.Random, called: list[int], reach: list[frozenset[int]]) -> SizedProgram:
    """A program calling the defs ``called`` and naming 50 to 300 defs in fields, keys and a string."""
    named = [def_name(i) for i in rng.sample(range(_DEFS), rng.randint(50, 300))]
    third = len(named) // 3
    fields = ", ".join(f".{name}" for name in named[:third])
    entries = ", ".join(f"{name}: 1" for name in named[third : 2 * third])
    words = " ".join(named[2 * third :])
    calls = ", ".join(f"({_call(i)})" for i in called)
    text = f'{{fields: [{fields}], entries: {{{entries}}}, words: "{words}", values: [{calls}]}}'
    return SizedProgram(text, frozenset().union(*(reach[i] for i in called)))
