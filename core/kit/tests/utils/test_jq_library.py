"""The jq library: its build from files of defs, its composition into a program's prelude, the provider."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

import jq
import pytest

from tai42_kit.utils.data import jq_library, jq_library_provider
from tai42_kit.utils.data.jq_errors import (
    JqCompileError,
    JqLibraryError,
)
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, LibraryDef, build_library
from tai42_kit.utils.data.jq_library_provider import bind_library_provider, bound_view, current_library, pinned
from tai42_kit.utils.data.jq_library_testing import provider_bound
from tai42_kit.utils.data.jq_reads.tokens import Token, tokenize
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first, undefined_calls
from tai42_kit.utils.data.jq_worker import ComposedDef, PlacedDef, _weight

from .jq_library_of_size import def_name, sized_library


class _Provider:
    """A provider of the owners' views a test sets, recording every ``note_reads``."""

    def __init__(self) -> None:
        self.views: dict[str | None, JqLibrary] = {}
        self.noted: list[frozenset[str]] = []

    async def view_of(self, owner: str | None) -> JqLibrary:
        return self.views[owner]

    def note_reads(self, files: Iterable[str]) -> None:
        self.noted.append(frozenset(files))


@pytest.fixture
def provider() -> Iterator[_Provider]:
    with provider_bound(_Provider()) as bound:
        yield bound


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
    assert first.defs == second.defs
    assert first.digest == second.digest


def test_the_same_name_and_arity_twice_is_refused_naming_both_files() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def same: 1;", "lib/b.jq": "def same: 2;"})
    assert str(excinfo.value) == "jq library def same/0 is defined twice: in 'lib/a.jq' and in 'lib/b.jq'"


def test_a_name_jq_defines_is_refused_naming_jqs_builtins_and_the_file() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def fine: 1;\ndef length: 2;"})
    assert str(excinfo.value) == "jq library def length/0 is defined twice: in jq's builtins and in 'lib/a.jq'"
    assert _order(build_library({"lib/a.jq": "def length($of): 2;"})) == ["length/1"]


def test_a_cycle_is_refused_naming_its_defs() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def ping: pong;", "lib/b.jq": "def pong: ping;\ndef free: 1;"})
    assert str(excinfo.value) == (
        "jq library defs call each other in a cycle: ping/0 ('lib/a.jq') -> pong/0 ('lib/b.jq') -> ping/0"
    )


def test_a_file_that_is_not_a_run_of_defs_defines_nothing_and_says_why() -> None:
    library = build_library({"lib/good.jq": "def fine: 1;", "lib/bad.jq": "def ok: 1;\n.a | .b"})
    assert _order(library) == ["fine/0"]
    assert library.files == ("lib/bad.jq", "lib/good.jq")
    assert library.unread.keys() == {"lib/bad.jq"}
    assert library.unread["lib/bad.jq"].startswith(" is not a run of top-level defs: ")


async def test_a_def_that_cannot_be_read_is_refused_where_it_is_called() -> None:
    library = build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": "def elsewhere: other::f;"})
    assert library.unread == {}
    with pinned(library):
        assert await run_jq_first("fine", None) == 1
        with pytest.raises(JqLibraryError) as excinfo:
            await run_jq_first("elsewhere", None)
        assert str(excinfo.value) == (
            "calls elsewhere/0 of jq library file 'lib/b.jq', which cannot be read: a module reference '::'"
        )


async def test_a_def_holding_jq_the_read_analysis_does_not_parse_builds_and_runs() -> None:
    with pinned(
        build_library(
            {
                "lib/a.jq": "def first_big: label $out | .[] | if . > 1 then ., break $out else empty end;",
                "lib/b.jq": "def either: . as [$x] ?// {k: $x} | {v: ($x | first_big)};",
                "lib/c.jq": 'def tabbed: .["x\ty"];',
            }
        )
    ):
        assert await run_jq_first("either", {"k": [1, 2, 3]}) == {"v": 2}
        assert await run_jq_first("tabbed", {"x\ty": 7}) == 7


def test_overloads_of_different_arity_are_kept_and_one_may_call_the_other() -> None:
    library = build_library({"lib/a.jq": "def pad(f): f + pad;\ndef pad: 1;"})
    assert _order(library) == ["pad/0", "pad/1"]
    assert library.defines("pad", 0)
    assert library.defines("pad", 1)


def test_no_files_is_the_empty_library() -> None:
    assert build_library({}) is NO_LIBRARY


def test_a_def_named_with_a_reserved_prefix_is_refused_naming_its_file() -> None:
    with pytest.raises(JqLibraryError) as excinfo:
        build_library({"lib/a.jq": "def fine: 1;", "lib/b.jq": "def tjq_x(f): f;"}, reserved_prefixes=("tjq_",))
    assert str(excinfo.value) == "jq library def tjq_x/1 in 'lib/b.jq': the prefix 'tjq_' is reserved"


def test_a_def_name_is_free_when_no_prefix_is_reserved() -> None:
    assert _order(build_library({"lib/a.jq": "def tjq_x: 1;"})) == ["tjq_x/0"]


def test_a_library_error_is_a_compile_error() -> None:
    assert issubclass(JqLibraryError, JqCompileError)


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
    assert composition.prelude == 'def base: 5;\ndef shout: "\\(base)!";\n'
    assert composition.files == frozenset({"lib/base.jq", "lib/words.jq"})
    assert composition.library_lines == 2


def test_a_library_def_calling_another_reaches_it() -> None:
    composition = build_library(_LIBRARY_FILES).compose("double", "")
    assert composition.prelude == "def base: 5;\ndef double: base * 2;\n"


def test_the_callers_prelude_reaching_a_library_def_composes_it_before_that_prelude() -> None:
    composition = build_library(_LIBRARY_FILES).compose("env_value", "def env_value: double + 1;")
    assert composition.prelude == "def base: 5;\ndef double: base * 2;\ndef env_value: double + 1;"
    assert composition.library == (
        ComposedDef(1, 1, "jq library file 'lib/base.jq'", "base/0"),
        ComposedDef(2, 1, "jq library file 'lib/math.jq'", "double/0"),
    )
    assert composition.own == (PlacedDef(3, 1, "env_value/0"),)


def test_a_program_reaching_no_library_def_keeps_the_prelude_defs_it_calls() -> None:
    composition = build_library(_LIBRARY_FILES).compose("own", "def own: 1;")
    assert (composition.prelude, composition.files, composition.library_lines) == ("def own: 1;", frozenset(), 0)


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
def test_a_file_with_a_comment_continued_onto_the_next_line_is_no_run_of_defs(end: str) -> None:
    library = build_library({"lib/a.jq": f"# a folder path, C:{end}\ndef twice($x): $x * 2;"})
    assert library.unread["lib/a.jq"].endswith(": a comment continued onto the next line")


_CALLERS_PRELUDE = (
    "def one: 1;\ndef unreached: shout;\ndef two: one + one; # doubled\ndef pair(f): f;\ndef pair: [two, double];"
)


def test_the_callers_prelude_is_cut_to_the_defs_the_program_reaches_in_prelude_order() -> None:
    composition = build_library(_LIBRARY_FILES).compose("pair", _CALLERS_PRELUDE)
    assert _own_prelude(composition) == ("def one: 1;\ndef two: one + one;\ndef pair(f): f;\ndef pair: [two, double];")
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
    with pinned(NO_LIBRARY):
        assert await run_jq_first(program, 1, prelude=prelude) == value


def test_a_program_the_reader_cannot_read_composes_the_defs_its_names_reach_and_its_prelude_whole() -> None:
    prelude = "def own: shout;\ndef other: 1;"
    composition = build_library(_LIBRARY_FILES).compose("double # continued \\\n", prelude)
    assert composition.prelude == f'def base: 5;\ndef double: base * 2;\ndef shout: "\\(base)!";\n{prelude}'
    assert composition.own == ()


@pytest.mark.parametrize(
    "prelude", ["def own: 1; # continued \\\n", "def own: lib::f;", "def broken: (;", "def f(a]: 1;"]
)
def test_a_prelude_the_reader_cannot_read_stays_whole(prelude: str) -> None:
    composition = build_library(_LIBRARY_FILES).compose("double", prelude)
    assert composition.prelude == f"def base: 5;\ndef double: base * 2;\n{prelude}"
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
    assert composition.prelude == f"def base: 5;\ndef double: base * 2;\n{prelude}"


def test_a_name_in_a_field_a_key_a_string_or_a_comment_reaches_no_def() -> None:
    composition = build_library(_LIBRARY_FILES).compose('.double | {shout: "double"} # shout', "")
    assert (composition.prelude, composition.files) == ("", frozenset())


def test_a_call_a_def_of_the_prelude_answers_reaches_no_library_def() -> None:
    library = build_library(_LIBRARY_FILES)
    assert library.compose("double", "def double: 1;").files == frozenset()
    # ``early`` stands before the prelude's own ``double``, so it calls the library's.
    composition = library.compose("early, double", "def early: double;\ndef double: 1;")
    assert composition.files == frozenset({"lib/base.jq", "lib/math.jq"})


_OWN_PRELUDE = "def own: double;\ndef other: shout;"


def test_only_the_names_the_library_defines_are_looked_up(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    sees = JqLibrary._sees

    def _recording(library: JqLibrary, principal: str | None, definition: LibraryDef) -> bool:
        asked.append(definition.key)
        return sees(library, principal, definition)

    monkeypatch.setattr(JqLibrary, "_sees", _recording)
    text = "double, " + ", ".join(f"n{n}" for n in range(1000)) + " # continued \\\n"
    assert build_library(_LIBRARY_FILES).compose(text, "").files == {"lib/base.jq", "lib/math.jq"}
    assert set(asked) == {"double/0", "base/0"}


def test_a_program_the_reader_cannot_read_is_not_searched_for_names_where_there_is_no_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jq_library, "_IDENTIFIER", None)
    assert NO_LIBRARY.compose("own # continued \\\n", _OWN_PRELUDE) == jq_library.Composition(_OWN_PRELUDE, ())


def _count_texts_read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every text a composition reads, in order."""
    read: list[str] = []

    def _counting(text: str) -> list[Token]:
        read.append(text)
        return tokenize(text)

    monkeypatch.setattr(jq_library, "tokenize", _counting)
    return read


def test_a_prelude_is_read_once_for_all_its_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    jq_library._callers_defs.cache_clear()
    library, other = build_library(_LIBRARY_FILES), build_library({"lib/other.jq": "def more: 1;"})
    read = _count_texts_read(monkeypatch)
    library.compose("own", _OWN_PRELUDE)
    library.compose("other", _OWN_PRELUDE)
    other.compose("own", _OWN_PRELUDE)
    assert [text for text in read if text == _OWN_PRELUDE] == [_OWN_PRELUDE]


def test_a_large_librarys_programs_compose_the_defs_they_call_and_nothing_of_the_others() -> None:
    sized = sized_library()
    library = build_library(sized.files)
    assert len(library.defs) == 3500
    assert 900 < len(sized.deepest.reached) <= 1000
    weight = 0
    for program in (*sized.programs, sized.deepest):
        names = {def_name(number) for number in program.reached}
        expected = "".join(f"{definition.text}\n" for definition in library.defs if definition.name in names)
        assert library.compose(program.text, "").prelude == expected
        weight += _weight(expected + program.text, {})
    assert weight < jq_settings().compiled_cache_bytes


def test_the_digest_is_of_the_file_ids_and_texts() -> None:
    digest = build_library({"lib/a.jq": "def a: 1;", "lib/b.jq": "def b: 2;"}).digest
    assert digest == build_library({"lib/b.jq": "def b: 2;", "lib/a.jq": "def a: 1;"}).digest
    assert digest != build_library({"lib/a.jq": "def a: 1;def b: 2;"}).digest
    # The other id sorts where the first one did: the ids alone differ, not the order of the texts.
    assert digest != build_library({"lib/aa.jq": "def a: 1;", "lib/b.jq": "def b: 2;"}).digest


async def test_a_lone_surrogate_in_a_composed_program_is_the_compiles_to_refuse() -> None:
    with pinned(build_library(_LIBRARY_FILES)), pytest.raises(JqCompileError, match="not valid Unicode text"):
        await compile_check('double, "\ud800"')


def test_the_empty_library_composes_the_callers_prelude_alone() -> None:
    composition = NO_LIBRARY.compose("own", "def own: 1;\ndef other: 2;")
    assert (composition.prelude, composition.files) == ("def own: 1;", frozenset())


# --------------------------------------------------------------------------- #
# the runner and the provider                                                  #
# --------------------------------------------------------------------------- #
async def test_the_runner_composes_the_library_and_reports_the_reached_files(provider: _Provider) -> None:
    with pinned(build_library(_LIBRARY_FILES)):
        assert await run_jq_first("double + .n", {"n": 1}) == 11
        await compile_check("shout")
        assert provider.noted == [
            frozenset({"lib/base.jq", "lib/math.jq"}),
            frozenset({"lib/base.jq", "lib/words.jq"}),
        ]


async def test_a_reloaded_library_never_serves_a_stale_compiled_program() -> None:
    with pinned(build_library({"lib/v.jq": "def version: 1;"})):
        assert await run_jq_first("version", None) == 1
    with pinned(build_library({"lib/v.jq": "def version: 2;"})):
        assert await run_jq_first("version", None) == 2


async def test_a_program_calling_a_name_no_library_defines_fails_as_jq_fails() -> None:
    with pinned(build_library(_LIBRARY_FILES)), pytest.raises(JqCompileError, match="nowhere/0 is not defined"):
        await compile_check("nowhere")


async def test_a_compile_error_in_the_callers_prelude_is_located_on_the_callers_own_line() -> None:
    with (
        pinned(build_library(_LIBRARY_FILES)),
        pytest.raises(JqCompileError, match=r"at <prelude>, def bad/0, line 1, column"),
    ):
        await compile_check("own | bad", prelude="def own: double;\ndef bad: undefined_here;")


async def test_the_library_is_the_innermost_one_bound() -> None:
    outer, inner = build_library({"lib/v.jq": "def version: 2;"}), build_library({"lib/v.jq": "def version: 1;"})
    with pinned(outer):
        with pinned(inner):
            assert await current_library() is inner
            assert await run_jq_first("version", None) == 1
        assert await current_library() is outer
        assert await run_jq_first("version", None) == 2


async def test_with_no_view_bound_nothing_is_composed(provider: _Provider) -> None:
    provider.views = {None: NO_LIBRARY}
    unbound = "no view of the jq library is bound: a jq program composes in the view its door binds"
    for composing in (current_library(), run_jq_first(".", None), compile_check("."), undefined_calls(["."])):
        with pytest.raises(RuntimeError) as refused:
            await composing
        assert str(refused.value) == unbound


async def test_bound_view_composes_with_the_providers_view_of_the_owner(provider: _Provider) -> None:
    provider.views = {
        "alice": build_library({"lib/a.jq": "def of_alice: 1;"}),
        "bob": build_library({"lib/b.jq": "def of_bob: 2;"}),
    }
    async with bound_view("alice"):
        assert await current_library() is provider.views["alice"]
        assert await run_jq_first("of_alice", None) == 1
        with pytest.raises(JqCompileError, match="of_bob/0 is not defined"):
            await run_jq_first("of_bob", None)


async def test_a_view_that_does_not_build_raises_at_the_blocks_entry(provider: _Provider) -> None:
    class _Broken(_Provider):
        async def view_of(self, owner: str | None) -> JqLibrary:
            raise JqLibraryError("refused")

    bind_library_provider(_Broken())
    with pytest.raises(JqLibraryError, match="refused"):
        async with bound_view("alice"):
            pytest.fail("the block was entered")


async def test_with_no_provider_bound_every_view_is_the_empty_library() -> None:
    assert isinstance(jq_library_provider._provider, jq_library_provider._NoLibrary)
    async with bound_view("alice"):
        assert await current_library() is NO_LIBRARY


async def test_a_compile_error_in_a_prelude_the_reader_cannot_read_is_located_by_its_line() -> None:
    with pinned(build_library(_LIBRARY_FILES)):
        prelude = "# continued \\\nhere\ndef own: double;\ndef bad: undefined_here;"
        with pytest.raises(JqCompileError, match=r"at <prelude>, line 4, column"):
            await compile_check("own | bad", prelude=prelude)


async def test_a_compile_error_inside_a_library_def_names_its_file_and_def() -> None:
    library = build_library({"lib/a.jq": "def base: 1;", "lib/b.jq": "def needs: base + $unbound;"})
    refusal = r"\$unbound is not defined at jq library file 'lib/b\.jq', def needs/0, line 1, column"
    with pinned(library), pytest.raises(JqCompileError, match=refusal):
        await compile_check("needs")


async def test_a_library_def_spanning_lines_is_located_on_its_own_line() -> None:
    library = build_library(
        {"lib/a.jq": "def base: 1;", "lib/b.jq": 'def text: "one\ntwo" + $unbound;', "lib/c.jq": "def ending: 2;"}
    )
    refusal = r"\$unbound is not defined at jq library file 'lib/b\.jq', def text/0, line 2, column"
    with pinned(library), pytest.raises(JqCompileError, match=refusal):
        await compile_check("base, text, ending")
