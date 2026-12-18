"""The jq library: its build from files of defs, its verify, its composition into a program's prelude, the provider."""

from __future__ import annotations

import importlib.metadata
import random
import time
from collections.abc import Iterable, Iterator

import pytest

pytest.importorskip("jq")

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
from tai42_kit.utils.data.jq_settings import jq_settings
from tai42_kit.utils.data.jq_util import compile_check, run_jq_first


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


_BUILTINS = (
    "ascii_downcase", "tostring", "tojson", "length", "keys", "to_entries", "add", "flatten", "unique", "sort",
    'splits("-")', 'test("a")', 'sub("a"; "b")', 'gsub("a"; "b")', 'ltrimstr("x")', 'join(",")', "map(.)",
    "select(. != null)", "with_entries(.)", "group_by(.)", "min_by(.)", "walk(.)", "todate", 'getpath(["a"])',
    "del(.a)", "implode", 'capture("(?<a>a)")', 'scan("a")', "limit(1; .[])", "until(. > 3; . + 1)", "range(3)",
    "combinations", "isempty(.[])", "tostream",
)  # fmt: skip


def _large_library_files(broken: int | None = None) -> dict[str, str]:
    """3,300 defs in 400 files: most reach a few defs, a backbone of every tenth def reaches up to ~960.

    The def numbered ``broken`` calls a name nothing defines.
    """
    rng = random.Random(7)
    files: list[list[str]] = [[] for _ in range(400)]
    backbone: list[int] = []
    for i in range(3300):
        callees: set[int] = set()
        if i % 10 == 0:
            callees.update(backbone[-1:])
            callees.update([rng.randrange(max(0, i - 6), i)] if i else [])
            backbone.append(i)
        elif i > 10 and rng.random() < 0.5:
            callees.add(rng.choice([j for j in range(i - 6, i) if j % 10]))
        calls = [f"f{j}" if j % 5 else f"f{j}(.)" for j in sorted(callees)]
        body = " | ".join([*calls, *rng.sample(_BUILTINS, 2), *(["missing_function"] if i == broken else [])])
        head = f"f{i}(p)" if i % 5 == 0 else f"f{i}"
        use = " | p" if i % 5 == 0 else ""
        files[i % 400].append(f"def {head}: .k{i} as $v | if $v == null then {body} else [$v, ({body})] end{use};")
    return {f"lib/m{n:03}.jq": "\n".join(rows) for n, rows in enumerate(files)}


async def test_a_large_library_verifies_inside_the_default_budget() -> None:
    assert jq_settings().timeout_seconds == 10
    await verify_library(build_library(_large_library_files()))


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
    library = build_library(_large_library_files(broken=2953))
    with pytest.raises(JqLibraryError) as excinfo:
        await verify_library(library)
    assert "missing_function/0 is not defined at jq library file 'lib/m153.jq', def f2953/0, line 1, column" in str(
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
    assert composition.prelude == "def base : 5 ;\ndef double : base * 2 ;\ndef env_value: double + 1;"


def test_a_program_reaching_no_library_def_keeps_its_prelude() -> None:
    composition = build_library(_LIBRARY_FILES).compose(".a", "def own: 1;")
    assert (composition.prelude, composition.files, composition.library_lines) == ("def own: 1;", frozenset(), 0)


def test_a_program_jq_cannot_read_composes_the_defs_its_names_reach() -> None:
    composition = build_library(_LIBRARY_FILES).compose("double # continued \\\n", "")
    assert composition.prelude == "def base : 5 ;\ndef double : base * 2 ;\n"


def test_a_name_in_a_string_or_a_comment_reaches_its_def() -> None:
    composition = build_library(_LIBRARY_FILES).compose('"double" # shout', "")
    assert composition.files == frozenset({"lib/base.jq", "lib/math.jq", "lib/words.jq"})


def test_a_ten_megabyte_program_composes_in_a_bounded_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JQ_COMPILED_CACHE_SOURCE_BYTES", str(16 * 1024 * 1024))
    unit = '{"field_name": .input.value | tostring, "other": (.items | map(.x + 1))} | '
    program = unit * (10_000_000 // len(unit)) + "double"
    library = build_library(_LIBRARY_FILES)
    started = time.process_time()
    composition = library.compose(program, "")
    assert time.process_time() - started < 1.0
    assert composition.files == frozenset({"lib/base.jq", "lib/math.jq"})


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

    def _counting(self: JqLibrary, text: str, prelude: str) -> jq_library.Composition:
        composed.append(text)
        return real(self, text, prelude)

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
    _bound_memo_to(monkeypatch, 64)
    library = build_library(_LIBRARY_FILES)
    library.compose("double", "")
    program = "double + " + "1 + " * 20 + "1"
    with pytest.raises(JqCacheBoundError) as exc:
        library.compose(program, "")
    size = _composition_bytes(program, build_library(_LIBRARY_FILES)._composed(program, ""))
    assert str(exc.value) == (
        f"jq composed program text is {size} bytes, over JQ_COMPILED_CACHE_SOURCE_BYTES=64; "
        "raise the bound or shrink the program"
    )


async def test_a_lone_surrogate_in_a_composed_program_is_the_compiles_to_refuse(provider: _Provider) -> None:
    provider.library = build_library(_LIBRARY_FILES)
    with pytest.raises(JqCompileError, match="not valid Unicode text"):
        await compile_check('double, "\ud800"')


def test_the_empty_library_composes_the_prelude_unchanged() -> None:
    composition = NO_LIBRARY.compose("anything", "def own: 1;")
    assert (composition.prelude, composition.files) == ("def own: 1;", frozenset())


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
    with pytest.raises(JqCompileError, match=r"at <prelude>, line 2, column"):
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
