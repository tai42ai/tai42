"""The jq library: its build from files of defs, its verify, its composition into a program's prelude, the provider."""

from __future__ import annotations

import importlib.metadata
import tracemalloc
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

import jq
import pytest
from tai42_contract.errors import ErrorKind, error_kind

from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data import jq_library
from tai42_kit.utils.data.jq_errors import (
    JqCacheBoundError,
    JqCompileError,
    JqLibraryError,
    JqLibraryProofTimeoutError,
)
from tai42_kit.utils.data.jq_library import (
    NO_LIBRARY,
    JqLibrary,
    bind_library_provider,
    build_library,
    compose_prelude,
    current_library,
    library_proof_id,
    pinned,
    verify_library,
)
from tai42_kit.utils.data.jq_reads.prelude_defs import reach
from tai42_kit.utils.data.jq_reads.tokens import Token, tokenize
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first
from tai42_kit.utils.data.jq_worker import ComposedDef, PlacedDef

from .jq_library_of_size import def_name, library_files, sized_library


class _Provider:
    """A provider holding a library a test swaps, recording every ``note_reads``."""

    def __init__(self, library: JqLibrary) -> None:
        self.library = library
        self.noted: list[frozenset[str]] = []

    async def current(self) -> JqLibrary:
        return self.library

    def note_reads(self, files: Iterable[str]) -> None:
        self.noted.append(frozenset(files))


@pytest.fixture
def provider() -> Iterator[_Provider]:
    bound = _Provider(NO_LIBRARY)
    replaced = bind_library_provider(bound)
    yield bound
    bind_library_provider(replaced)


def _order(library: JqLibrary) -> list[str]:
    return [f"{definition.name}/{definition.arity}" for definition in library.defs]


# --------------------------------------------------------------------------- #
# build                                                                        #
# --------------------------------------------------------------------------- #
def test_each_def_follows_every_library_def_it_calls_whatever_the_file_order() -> None:
    library = build_library(
        {
            "lib/a.jq": "def top: middle + 1;\ndef alone: 0;",
            "lib/b.jq": "def middle: base * 2;",
            "lib/c.jq": "def base: 5;",
        }
    )
    order = _order(library)
    assert order.index("base/0") < order.index("middle/0") < order.index("top/0")
    assert order == ["alone/0", "base/0", "middle/0", "top/0"]
    assert library.files == ("lib/a.jq", "lib/b.jq", "lib/c.jq")


def test_the_build_is_deterministic_over_its_input() -> None:
    files = {"x/one.jq": "def p: q;\ndef q: 1;", "x/two.jq": "def r: p;"}
    first, second = build_library(files), build_library(dict(reversed(list(files.items()))))
    assert first.text == second.text
    assert first.digest == second.digest


def test_the_same_name_and_arity_twice_is_refused_naming_both_files() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def same: 1;", "lib/b.jq": "def same: 2;"})
    assert str(excinfo.value) == "jq library def same/0 is defined twice: in 'lib/a.jq' and in 'lib/b.jq'"


def test_a_cycle_is_refused_naming_its_defs() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def ping: pong;", "lib/b.jq": "def pong: ping;\ndef free: 1;"})
    assert str(excinfo.value) == (
        "jq library defs call each other in a cycle: ping/0 ('lib/a.jq') -> pong/0 ('lib/b.jq') -> ping/0"
    )


def test_a_file_that_is_not_a_run_of_defs_is_refused_naming_it() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/good.jq": "def fine: 1;", "lib/bad.jq": "def ok: 1;\n.a | .b"})
    assert str(excinfo.value).startswith("jq library file 'lib/bad.jq' is not a run of top-level defs: ")


def test_a_def_outside_the_jq_a_library_def_may_hold_is_refused_naming_it() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": "def elsewhere: other::f;"})
    assert str(excinfo.value) == (
        "jq library file 'lib/b.jq', def elsewhere/0: a module reference '::' is outside the jq a library def may hold"
    )


async def test_a_def_holding_jq_the_read_analysis_does_not_parse_builds_verifies_and_runs(provider: _Provider) -> None:
    provider.library = build_library(
        {
            "lib/a.jq": "def first_big: label $out | .[] | if . > 1 then ., break $out else empty end;",
            "lib/b.jq": "def either: . as [$x] ?// {k: $x} | {v: ($x | first_big)};",
            "lib/c.jq": 'def tabbed: .["x\ty"];',
        }
    )
    await verify_library(provider.library)
    assert provider.library.defs[1].calls == frozenset({"first_big/0"})
    assert await run_jq_first("either", {"k": [1, 2, 3]}) == {"v": 2}
    assert await run_jq_first("tabbed", {"x\ty": 7}) == 7


def test_overloads_of_different_arity_are_kept_and_one_may_call_the_other() -> None:
    library = build_library({"lib/a.jq": "def pad(f): f + pad;\ndef pad: 1;"})
    assert _order(library) == ["pad/0", "pad/1"]
    assert library.defs[1].calls == frozenset({"pad/0"})


def test_a_def_records_its_free_calls_only() -> None:
    library = build_library(
        {"lib/a.jq": "def walker(f): def inner: f | other; inner | walker(f) | map(.) | select(. > 0) | @base64;"}
    )
    assert library.defs[0].calls == frozenset({"other/0", "map/1", "select/1"})


def test_no_files_is_the_empty_library() -> None:
    assert build_library({}) is NO_LIBRARY


def test_a_def_named_with_a_reserved_prefix_is_refused_naming_its_file() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": "def tjq_x(f): f;"}, reserved_prefixes=("tjq_",))
    assert str(excinfo.value) == "jq library def tjq_x/1 in 'lib/b.jq': the prefix 'tjq_' is reserved"


def test_a_def_name_is_free_when_no_prefix_is_reserved() -> None:
    assert _order(build_library({"lib/a.jq": "def tjq_x: 1;"})) == ["tjq_x/0"]


async def test_a_library_that_compiles_whole_verifies() -> None:
    await verify_library(
        build_library({"lib/a.jq": 'def greet($who): "hi \\($who)";', "lib/b.jq": "def twice: greet(.) * 2;"})
    )


@pytest.mark.parametrize("variable", ["declarations", "nothere"])
async def test_a_def_reading_a_variable_it_does_not_bind_fails_the_verify_naming_it(variable: str) -> None:
    library = build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": f"def reads: ${variable}.x;"})
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(library)
    assert f"${variable} is not defined at jq library file 'lib/b.jq', def reads/0, line 1, column" in str(
        excinfo.value
    )


async def test_a_def_reading_only_its_arguments_and_bindings_verifies() -> None:
    await verify_library(
        build_library({"lib/a.jq": "def told($params; $declarations): $declarations.x as $x | [$params, $x];"})
    )


async def test_a_def_reading_jqs_location_variable_verifies() -> None:
    await verify_library(build_library({"lib/a.jq": "def where: $__loc__.line;"}))


async def test_a_def_reading_the_process_environment_is_refused_naming_it() -> None:
    library = build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": "def env: $ENV.HOME;"})
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(library)
    assert str(excinfo.value).startswith("jq library file 'lib/b.jq', def env/0 does not compile: jq: $ENV is disabled")


@pytest.mark.parametrize("arity", ["", "(f)", "(f; $g)"])
async def test_a_def_jq_refuses_fails_the_verify_naming_its_file(arity: str) -> None:
    library = build_library(
        {"lib/a.jq": "def fine: 1;", "lib/b.jq": f"def broken{arity}: missing_function;", "lib/c.jq": "def last: 2;"}
    )
    name = f"broken/{arity.count(';') + 1 if arity else 0}"
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(library)
    message = str(excinfo.value)
    assert message.startswith("jq library does not compile: ")
    assert f"missing_function/0 is not defined at jq library file 'lib/b.jq', def {name}, line 1, column" in message


async def test_a_refusal_before_jq_reads_the_text_names_the_file() -> None:
    library = build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": "def leak: $__in;"})
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(library)
    assert str(excinfo.value).startswith(
        "jq library file 'lib/b.jq', def leak/0 does not compile: jq: $__in is reserved"
    )


async def test_a_library_error_is_a_compile_error() -> None:
    assert issubclass(JqLibraryError, JqCompileError)


async def test_a_large_library_verifies_inside_the_default_budget() -> None:
    assert jq_settings().timeout_seconds == 10
    await verify_library(build_library(library_files()))


class _TimedOutPool:
    """A compute pool whose every job ran past its budget, recording each timeout it was given."""

    def __init__(self) -> None:
        self.timeouts: list[float | None] = []

    async def run(self, fn: object, /, *args: object, timeout: float | None = None) -> object:
        self.timeouts.append(timeout)
        raise TimeoutError("the job ran past its budget")


async def test_a_proof_whose_compile_runs_past_the_budget_is_unproven_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _TimedOutPool()
    monkeypatch.setattr(jq_library, "compute_pool", lambda: pool)
    budget = jq_settings().timeout_seconds

    with pytest.raises(JqLibraryProofTimeoutError) as excinfo:
        await verify_library(build_library({"lib/a.jq": "def first: 1;", "lib/b.jq": "def second: 2;"}))

    assert not isinstance(excinfo.value, JqLibraryError)
    assert error_kind(excinfo.value) is ErrorKind.UNAVAILABLE
    assert str(excinfo.value) == (
        "jq library compile of the 2 defs reached from file 'lib/a.jq', def first/0 to file 'lib/b.jq', def second/0 "
        f"ran past {budget}s (JQ_TIMEOUT_SECONDS); its worker was killed"
    )
    assert pool.timeouts == [budget]


def test_a_proof_id_is_the_engine_and_the_text() -> None:
    files = {"lib/a.jq": "def first: 1;"}
    same = library_proof_id(build_library(files))

    assert library_proof_id(build_library(dict(files))) == same
    assert library_proof_id(build_library({"lib/a.jq": "def first: 2;"})) != same
    assert same.startswith(f"{importlib.metadata.version('jq')}:")


async def test_a_broken_def_deep_in_a_large_library_is_named() -> None:
    library = build_library(library_files(broken=2953))
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(library)
    assert "missing_function/0 is not defined at jq library file 'lib/m13.jq', def f2953/0, line 1, column" in str(
        excinfo.value
    )


async def test_a_def_reaching_more_defs_than_one_compile_may_hold_is_refused_naming_it() -> None:
    limit = jq_library._CHUNK_DEFS
    chain = "\n".join(["def c0: 0;", *(f"def c{i}: c{i - 1} + 1;" for i in range(1, limit + 1))])
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(build_library({"lib/a.jq": "def fine: 1;", "lib/chain.jq": chain}))
    assert str(excinfo.value) == (
        f"jq library file 'lib/chain.jq', def c{limit}/0 reaches {limit + 1} defs, more than the {limit} a jq "
        "program calling it may hold"
    )


# --------------------------------------------------------------------------- #
# composition                                                                  #
# --------------------------------------------------------------------------- #
_LIBRARY_FILES = {
    "lib/base.jq": "def base: 5;\ndef unused: 0;",
    "lib/math.jq": "def double: base * 2;",
    "lib/words.jq": 'def shout: "\\(base)!";',
}


def test_a_program_composes_only_the_defs_it_reaches() -> None:
    composition = build_library(_LIBRARY_FILES).compose("shout", "")
    assert composition.prelude == 'def base : 5 ;\ndef shout : "\\(base)!" ;\n'
    assert composition.files == frozenset({"lib/base.jq", "lib/words.jq"})
    assert composition.library_lines == 2


def test_a_library_def_calling_another_reaches_it() -> None:
    composition = build_library(_LIBRARY_FILES).compose("double", "")
    assert composition.prelude == "def base : 5 ;\ndef double : base * 2 ;\n"


def test_the_callers_prelude_reaching_a_library_def_composes_it_before_that_prelude() -> None:
    composition = build_library(_LIBRARY_FILES).compose("env_value", "def env_value: double + 1;")
    assert composition.prelude == "def base : 5 ;\ndef double : base * 2 ;\ndef env_value : double + 1 ;"
    assert composition.library == (
        ComposedDef(1, 1, "lib/base.jq", "base/0"),
        ComposedDef(2, 1, "lib/math.jq", "double/0"),
    )
    assert composition.own == (PlacedDef(3, 1, "env_value/0"),)


def test_a_program_reaching_no_library_def_keeps_the_prelude_defs_it_calls() -> None:
    composition = build_library(_LIBRARY_FILES).compose("own", "def own: 1;")
    assert (composition.prelude, composition.files, composition.library_lines) == ("def own : 1 ;", frozenset(), 0)


def _own_prelude(composition: jq_library.Composition) -> str:
    """The part of the composed prelude that follows the library's defs."""
    return composition.prelude.split("\n", composition.library_lines)[-1]


@pytest.mark.parametrize("end", ["\\\\", "\\\\\r", "\\\\\\\\"])
def test_a_library_comment_that_ends_in_escaped_backslashes_ends_at_its_line(end: str) -> None:
    text = f"# a folder path, C:{end}\ndef twice($x): $x * 2;"
    assert jq.compile(f"{text} twice(4)").input(None).first() == 8
    composition = build_library({"lib/a.jq": text}).compose("twice(4)", "")
    assert jq.compile(f"{composition.prelude}twice(4)").input(None).first() == 8


@pytest.mark.parametrize("end", ["\\", "\\\r", "\\\\\\"])
def test_a_library_comment_continued_onto_the_next_line_is_refused(end: str) -> None:
    with pytest.raises(ValueError, match="a comment continued onto the next line"):
        build_library({"lib/a.jq": f"# a folder path, C:{end}\ndef twice($x): $x * 2;"})


_CALLERS_PRELUDE = (
    "def one: 1;\ndef unreached: shout;\ndef two: one + one; # doubled\ndef pair(f): f;\ndef pair: [two, double];"
)


def test_the_callers_prelude_is_cut_to_the_defs_the_program_reaches_in_prelude_order() -> None:
    composition = build_library(_LIBRARY_FILES).compose("pair", _CALLERS_PRELUDE)
    assert _own_prelude(composition) == (
        "def one : 1 ;\ndef two : one + one ;\ndef pair ( f ) : f ;\ndef pair : [ two , double ] ;"
    )
    assert composition.files == frozenset({"lib/base.jq", "lib/math.jq"})


def test_a_program_calling_no_def_of_its_prelude_carries_none_of_it() -> None:
    composition = build_library(_LIBRARY_FILES).compose('.pair | {two: "one"}', _CALLERS_PRELUDE)
    assert (composition.prelude, composition.library, composition.own) == ("", (), ())


@pytest.mark.parametrize(
    ("program", "prelude", "value"),
    [
        ("..", "def recurse: 7;", 7),
        ('"\\(.)"', 'def format($f): "seven";', "seven"),
        ("@json", "def format($f): 7;", 7),
        (". + 1", "def _plus($a; $b): 7;", 7),
        ("-.", "def _negate: 7;", 7),
        (". |= 1", "def _modify(p; f): 7;", 7),
        ("[label $out | 1, break $out]", "def error: 7;", [1, 7]),
        ("true(1)", "def true(f): f + 1;", 2),
    ],
)
async def test_a_prelude_def_of_a_function_jqs_syntax_calls_still_answers_it(
    program: str, prelude: str, value: object
) -> None:
    assert await run_jq_first(program, 1, prelude=prelude) == value


def test_a_program_the_reader_cannot_read_composes_the_defs_its_names_reach_and_its_prelude_whole() -> None:
    prelude = "def own: shout;\ndef other: 1;"
    composition = build_library(_LIBRARY_FILES).compose("double # continued \\\n", prelude)
    assert composition.prelude == f'def base : 5 ;\ndef double : base * 2 ;\ndef shout : "\\(base)!" ;\n{prelude}'
    assert composition.own == ()


@pytest.mark.parametrize(
    "prelude", ["def own: 1; # continued \\\n", "def own: lib::f;", "def broken: (;", "def f(a]: 1;"]
)
def test_a_prelude_the_reader_cannot_read_stays_whole(prelude: str) -> None:
    composition = build_library(_LIBRARY_FILES).compose("double", prelude)
    assert composition.prelude == f"def base : 5 ;\ndef double : base * 2 ;\n{prelude}"
    assert composition.own == ()


@pytest.mark.parametrize(
    ("text", "prelude"),
    [
        pytest.param("(" * 5000 + "own" + ")" * 5000, "def own: double;", id="text"),
        pytest.param("own", f"def own: {'(' * 5000}double{')' * 5000};", id="prelude"),
    ],
)
def test_a_program_nested_deeper_than_the_reader_goes_composes_the_defs_its_names_reach(
    text: str, prelude: str
) -> None:
    composition = build_library(_LIBRARY_FILES).compose(text, prelude)
    assert composition.prelude == f"def base : 5 ;\ndef double : base * 2 ;\n{prelude}"


def test_a_name_in_a_field_a_key_a_string_or_a_comment_reaches_no_def() -> None:
    composition = build_library(_LIBRARY_FILES).compose('.double | {shout: "double"} # shout', "")
    assert (composition.prelude, composition.files) == ("", frozenset())


@pytest.mark.parametrize(("text", "prelude"), [("double + " + "1 + " * 20 + "1", ""), (".", "def own: 1;" * 8)])
def test_a_program_whose_text_or_prelude_alone_exceeds_the_bound_is_refused_before_it_is_composed(
    monkeypatch: pytest.MonkeyPatch, text: str, prelude: str
) -> None:
    _bound_memo_to(monkeypatch, 64)
    composed = _count_compositions(monkeypatch)
    with pytest.raises(JqCacheBoundError) as exc:
        build_library(_LIBRARY_FILES).compose(text, prelude)
    size = max(len(text), len(prelude))
    assert str(exc.value) == (
        f"jq composed program text is {size} bytes, over JQ_COMPILED_CACHE_SOURCE_BYTES=64; "
        "raise the bound or shrink the program"
    )
    assert composed == []


_LARGEST_READ = 128 * 1024
_OWN_PRELUDE = "def own: double;\ndef other: shout;"
_OWN_CUT = "def base : 5 ;\ndef double : base * 2 ;\ndef own : double ;"
_WHOLE_LIBRARY = 'def base : 5 ;\ndef double : base * 2 ;\ndef shout : "\\(base)!" ;\n'


def _padded(text: str, size: int) -> str:
    return text + " " * (size - len(text))


@pytest.mark.parametrize("text_size", [len("own"), _LARGEST_READ // 2, _LARGEST_READ - len(_OWN_PRELUDE)])
def test_a_text_and_a_prelude_of_128_kib_together_are_read_by_their_calls(text_size: int) -> None:
    text, prelude = _padded("own", text_size), _padded(_OWN_PRELUDE, _LARGEST_READ - text_size)
    assert build_library(_LIBRARY_FILES).compose(text, prelude).prelude == _OWN_CUT


@pytest.mark.parametrize(
    ("text", "prelude"),
    [
        pytest.param(_padded("own", _LARGEST_READ), _OWN_PRELUDE, id="large-text"),
        pytest.param("own", _padded(_OWN_PRELUDE, _LARGEST_READ), id="large-prelude"),
        pytest.param(_padded("own", _LARGEST_READ // 2 + 1), _padded(_OWN_PRELUDE, _LARGEST_READ // 2), id="together"),
        pytest.param('own, "' + "é" * (_LARGEST_READ // 2) + '"', _OWN_PRELUDE, id="in-bytes"),
    ],
)
def test_a_larger_pair_composes_the_defs_its_names_reach_and_its_prelude_whole(text: str, prelude: str) -> None:
    composition = build_library(_LIBRARY_FILES).compose(text, prelude)
    assert composition.prelude == _WHOLE_LIBRARY + prelude
    assert composition.own == ()


def test_only_the_names_the_library_defines_are_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    followed: list[str] = []

    def _recording(names: Iterable[str], by_name: Mapping[str, Sequence[object]], onward: Callable) -> list:
        followed.extend(names)
        return reach(followed, by_name, onward)

    monkeypatch.setattr(jq_library, "reach", _recording)
    text = _padded("double, " + ", ".join(f"n{n}" for n in range(1000)), _LARGEST_READ + 1)
    build_library(_LIBRARY_FILES).compose(text, "")
    assert followed == ["double"]


def test_a_large_program_with_no_library_is_not_searched_for_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jq_library, "_IDENTIFIER", None)
    text = _padded("own", _LARGEST_READ + 1)
    assert NO_LIBRARY.compose(text, _OWN_PRELUDE) == jq_library.Composition(_OWN_PRELUDE, ())


async def test_a_program_is_composed_in_the_calling_process_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_pool() -> None:
        raise AssertionError("a composition took the compute pool")

    monkeypatch.setattr(jq_library, "compute_pool", _no_pool)
    with pinned(build_library(_LIBRARY_FILES)):
        assert (await compose_prelude("own", _OWN_PRELUDE)).prelude == _OWN_CUT


def _count_texts_read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every text a composition reads, in order."""
    read: list[str] = []

    def _counting(text: str) -> list[Token]:
        read.append(text)
        return tokenize(text)

    monkeypatch.setattr(jq_library, "tokenize", _counting)
    return read


def test_a_prelude_is_read_once_for_all_its_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    library, other = build_library(_LIBRARY_FILES), build_library({"lib/other.jq": "def more: 1;"})
    read = _count_texts_read(monkeypatch)
    library.compose("own", _OWN_PRELUDE)
    library.compose("other", _OWN_PRELUDE)
    other.compose("own", _OWN_PRELUDE)
    assert [text for text in read if text == _OWN_PRELUDE] == [_OWN_PRELUDE]


def test_the_defs_of_the_preludes_share_the_compositions_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    prelude = "def own: 1;" + "def f: 2;" * 10
    composed = len("own") + len("def own : 1 ;")
    _bound_memo_to(monkeypatch, len(prelude) + composed)
    read = _count_texts_read(monkeypatch)
    library = build_library({})
    library.compose("own", prelude)
    library.compose("own ", prelude)
    assert read.count(prelude) == 1
    _bound_memo_to(monkeypatch, len(prelude) + composed - 1)
    library.compose("own", prelude)
    library.compose("own ", prelude)
    assert read.count(prelude) == 3


def test_the_memory_the_preludes_hold_stops_growing_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    _bound_memo_to(monkeypatch, 256 * 1024)
    uncalled = "".join(f"def f{n}: .a{n} | .b{n} + {n};\n" for n in range(700))
    assert 256 * 1024 // 16 < len(uncalled) < 256 * 1024 // 8
    library = build_library(_LIBRARY_FILES)
    held: list[int] = []
    tracemalloc.start()
    try:
        for n in range(64):
            assert len(library.compose("own", f"def own: double + {n};\n{uncalled}").own) == 1
            held.append(tracemalloc.get_traced_memory()[0])
    finally:
        tracemalloc.stop()
    assert held[-1] < 1.1 * held[15]


def test_a_large_librarys_programs_compose_the_defs_they_call_and_nothing_of_the_others() -> None:
    sized = sized_library()
    library = build_library(sized.files)
    assert len(library.defs) == 3500
    assert 900 < len(sized.deepest.reached) <= 1000
    called_bytes = 0
    for program in (*sized.programs, sized.deepest):
        names = {def_name(number) for number in program.reached}
        expected = "".join(f"{definition.text}\n" for definition in library.defs if definition.name in names)
        assert library.compose(program.text, "").prelude == expected
        called_bytes += len(program.text) + len(expected)
    assert called_bytes < jq_settings().compiled_cache_source_bytes


def test_a_composition_is_memoized_by_the_files_its_library_was_built_from() -> None:
    library = build_library(_LIBRARY_FILES)
    first = library.compose("double", "")
    assert library.compose("double", "") is first
    assert build_library(dict(_LIBRARY_FILES)).compose("double", "") is first
    assert build_library({**_LIBRARY_FILES, "lib/more.jq": "def more: 1;"}).compose("double", "") is not first


def test_libraries_of_one_text_whose_defs_come_from_different_files_do_not_share_a_composition() -> None:
    first = build_library({"lib/a.jq": "def x: 1; def z: y;", "lib/b.jq": "def y: 2;"})
    second = build_library({"lib/a.jq": "def x: 1;", "lib/b.jq": "def y: 2; def z: y;"})
    assert first.digest == second.digest
    assert first.compose("z", "").files == frozenset({"lib/a.jq", "lib/b.jq"})
    assert second.compose("z", "").files == frozenset({"lib/b.jq"})


def test_the_sources_digest_is_of_the_file_ids_and_texts() -> None:
    files = {"lib/a.jq": "def a: 1;", "lib/b.jq": "def b: 2;"}
    library = build_library(files)
    assert library.sources_digest == jq_library.library_sources_digest(dict(reversed(list(files.items()))))
    assert library.sources_digest != jq_library.library_sources_digest({"lib/a.jq": "def a: 1;def b: 2;"})
    assert library.sources_digest != jq_library.library_sources_digest(
        {"lib/c.jq": "def a: 1;", "lib/b.jq": "def b: 2;"}
    )
    assert NO_LIBRARY.sources_digest == jq_library.library_sources_digest({})


def test_two_callers_preludes_under_one_program_text_do_not_share_a_composition() -> None:
    library = build_library(_LIBRARY_FILES)
    first, second = library.compose("own", "def own: 1;"), library.compose("own", "def own: 2;")
    assert (first.prelude, second.prelude) == ("def own : 1 ;", "def own : 2 ;")
    assert library.compose("own", "def own: 1;") is first
    assert library.compose("own", "def own: 2;") is second


def _composition_bytes(text: str, composition: jq_library.Composition) -> int:
    """The weight a composition takes in the composition memo: the bytes of the program text it stands for."""
    return len(text.encode("utf-8")) + len(composition.prelude.encode("utf-8"))


def _bound_memo_to(monkeypatch: pytest.MonkeyPatch, source_bytes: int) -> None:
    monkeypatch.setenv("JQ_COMPILED_CACHE_SOURCE_BYTES", str(source_bytes))
    reset_all_settings()


def _count_compositions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every program text a library composes afresh, in order."""
    composed: list[str] = []
    real = JqLibrary._composed

    def _counting(self: JqLibrary, text: str, prelude: str, **size: bool) -> jq_library.Composition:
        composed.append(text)
        return real(self, text, prelude, **size)

    monkeypatch.setattr(JqLibrary, "_composed", _counting)
    return composed


def test_the_composition_memo_holds_at_most_the_bound_in_bytes_of_program_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weigh = build_library(_LIBRARY_FILES)
    bound = (
        _composition_bytes("double", weigh.compose("double", ""))
        + _composition_bytes("shout", weigh.compose("shout", ""))
        - 1
    )
    _bound_memo_to(monkeypatch, bound)
    composed = _count_compositions(monkeypatch)
    library = build_library(_LIBRARY_FILES)
    library.compose("double", "")
    library.compose("shout", "")
    library.compose("shout", "")
    library.compose("double", "")
    assert composed == ["double", "shout", "double"]


def test_the_compositions_of_every_library_share_one_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    other_files = {"lib/other.jq": "def double: 3;"}
    bound = (
        _composition_bytes("double", build_library(_LIBRARY_FILES).compose("double", ""))
        + _composition_bytes("double", build_library(other_files).compose("double", ""))
        - 1
    )
    _bound_memo_to(monkeypatch, bound)
    composed = _count_compositions(monkeypatch)
    library, other = build_library(_LIBRARY_FILES), build_library(other_files)
    library.compose("double", "")
    other.compose("double", "")
    library.compose("double", "")
    assert composed == ["double", "double", "double"]


def test_a_settings_reset_drops_every_memoized_composition(monkeypatch: pytest.MonkeyPatch) -> None:
    composed = _count_compositions(monkeypatch)
    library = build_library(_LIBRARY_FILES)
    library.compose("double", "")
    library.compose("double", "")
    reset_all_settings()
    library.compose("double", "")
    assert composed == ["double", "double"]


def test_compositions_reaching_no_library_def_are_bounded_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _bound_memo_to(monkeypatch, 1024)
    composed = _count_compositions(monkeypatch)
    library = build_library(_LIBRARY_FILES)
    for n in range(1000):
        library.compose(f".a{n}", "")
    library.compose(".a0", "")
    assert composed.count(".a0") == 2


def test_a_composition_heavier_than_the_bound_raises_at_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    _bound_memo_to(monkeypatch, 100)
    library = build_library(_LIBRARY_FILES)
    library.compose("double", "")
    program = "double + " + "1 + " * 20 + "1"
    with pytest.raises(JqCacheBoundError) as exc:
        library.compose(program, "")
    size = len(program) + len("def base : 5 ;\ndef double : base * 2 ;\n")
    assert str(exc.value) == (
        f"jq composed program text is {size} bytes, over JQ_COMPILED_CACHE_SOURCE_BYTES=100; "
        "raise the bound or shrink the program"
    )


def test_a_bound_lowered_while_a_program_is_composed_refuses_it_as_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    real = JqLibrary._composed

    def _lowering(self: JqLibrary, text: str, prelude: str, **size: bool) -> jq_library.Composition:
        _bound_memo_to(monkeypatch, 20)
        return real(self, text, prelude, **size)

    monkeypatch.setattr(JqLibrary, "_composed", _lowering)
    with pytest.raises(JqCacheBoundError, match="JQ_COMPILED_CACHE_SOURCE_BYTES=20;"):
        build_library(_LIBRARY_FILES).compose("double", "")


async def test_a_lone_surrogate_in_a_composed_program_is_the_compiles_to_refuse(provider: _Provider) -> None:
    provider.library = build_library(_LIBRARY_FILES)
    with pytest.raises(JqCompileError, match="not valid Unicode text"):
        await compile_check('double, "\ud800"')


def test_the_empty_library_composes_the_callers_prelude_alone() -> None:
    composition = NO_LIBRARY.compose("own", "def own: 1;\ndef other: 2;")
    assert (composition.prelude, composition.files) == ("def own : 1 ;", frozenset())


# --------------------------------------------------------------------------- #
# the runner and the provider                                                  #
# --------------------------------------------------------------------------- #
async def test_the_runner_composes_the_library_and_reports_the_reached_files(provider: _Provider) -> None:
    provider.library = build_library(_LIBRARY_FILES)
    assert await run_jq_first("double + .n", {"n": 1}) == 11
    await compile_check("shout")
    assert provider.noted == [
        frozenset({"lib/base.jq", "lib/math.jq"}),
        frozenset({"lib/base.jq", "lib/words.jq"}),
    ]


async def test_a_reloaded_library_never_serves_a_stale_compiled_program(provider: _Provider) -> None:
    provider.library = build_library({"lib/v.jq": "def version: 1;"})
    assert await run_jq_first("version", None) == 1
    provider.library = build_library({"lib/v.jq": "def version: 2;"})
    assert await run_jq_first("version", None) == 2


async def test_a_program_calling_a_name_no_library_defines_fails_as_jq_fails(provider: _Provider) -> None:
    provider.library = build_library(_LIBRARY_FILES)
    with pytest.raises(JqCompileError, match="nowhere/0 is not defined"):
        await compile_check("nowhere")


async def test_a_compile_error_in_the_callers_prelude_is_located_on_the_callers_own_line(provider: _Provider) -> None:
    provider.library = build_library(_LIBRARY_FILES)
    with pytest.raises(JqCompileError, match=r"at <prelude>, def bad/0, line 1, column"):
        await compile_check("own | bad", prelude="def own: double;\ndef bad: undefined_here;")


async def test_a_library_that_fails_to_load_fails_every_program(provider: _Provider) -> None:
    class _Broken(_Provider):
        async def current(self) -> JqLibrary:
            raise JqLibraryError("jq library file 'lib/x.jq' is not a run of top-level defs: refused")

    bind_library_provider(_Broken(NO_LIBRARY))
    with pytest.raises(JqLibraryError, match=r"lib/x\.jq"):
        await run_jq_first(".", {})


async def test_a_pinned_library_is_used_instead_of_the_providers(provider: _Provider) -> None:
    provider.library = build_library({"lib/v.jq": "def version: 2;"})
    with pinned(build_library({"lib/v.jq": "def version: 1;"})):
        assert await run_jq_first("version", None) == 1
    assert await run_jq_first("version", None) == 2


async def test_the_current_library_is_the_pinned_one_else_the_providers(provider: _Provider) -> None:
    provided = build_library({"lib/v.jq": "def version: 2;"})
    held = build_library({"lib/v.jq": "def version: 1;"})
    provider.library = provided
    assert await current_library() is provided
    with pinned(held):
        assert await current_library() is held
    assert await current_library() is provided


async def test_with_no_provider_bound_the_library_is_empty() -> None:
    composition = await compose_prelude("version", "")
    assert (composition.prelude, composition.files) == ("", frozenset())
    assert isinstance(jq_library._provider, jq_library._NoLibrary)


async def test_a_compile_error_in_a_prelude_the_reader_cannot_read_is_located_by_its_line(provider: _Provider) -> None:
    provider.library = build_library(_LIBRARY_FILES)
    prelude = "# continued \\\nhere\ndef own: double;\ndef bad: undefined_here;"
    with pytest.raises(JqCompileError, match=r"at <prelude>, line 4, column"):
        await compile_check("own | bad", prelude=prelude)


async def test_a_compile_error_inside_a_library_def_names_its_file_and_def(provider: _Provider) -> None:
    provider.library = build_library({"lib/a.jq": "def base: 1;", "lib/b.jq": "def needs: base + $unbound;"})
    with pytest.raises(
        JqCompileError, match=r"\$unbound is not defined at jq library file 'lib/b\.jq', def needs/0, line 1, column"
    ):
        await compile_check("needs")


async def test_a_library_def_spanning_lines_is_located_on_its_own_line(provider: _Provider) -> None:
    provider.library = build_library(
        {"lib/a.jq": "def base: 1;", "lib/b.jq": 'def text: "one\ntwo" + $unbound;', "lib/c.jq": "def last: 2;"}
    )
    with pytest.raises(
        JqCompileError, match=r"\$unbound is not defined at jq library file 'lib/b\.jq', def text/0, line 2, column"
    ):
        await compile_check("base, text, last")
