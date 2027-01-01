"""The jq library as an index of texts, and the jobs that run over it in a compute worker."""

import os
from collections.abc import Mapping
from dataclasses import replace

import pytest
from tai42_contract.jq_library import FunctionText

from tai42_kit.compute import compute_pool
from tai42_kit.compute.testing import one_compute_worker
from tai42_kit.states.template_jq import attachment_functions
from tai42_kit.utils.data import jq_util, jq_worker
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError, JqCompileError, JqLibraryError, LibraryNeeded
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_util import (
    compile_check,
    library_refusals,
    run_jq_bounded,
    run_jq_first,
    run_with_library,
    undefined_calls,
)
from tai42_kit.utils.data.jq_worker import (
    JqProgram,
    composed_source,
    library_job,
    refused_defs_job,
    undefined_calls_job,
)


def _function(name: str, body: str, source: str = "a text") -> FunctionText:
    return FunctionText(name, 1, f"def {name}($x): {body};", source)


class TestTheLibraryOfFilesAndTexts:
    def test_it_lists_a_text_it_does_not_read(self) -> None:
        library = build_library({"lib/a.jq": "def a: 1;"}, [_function("open", '"')])
        assert [(one.key, one.source) for one in library.defs] == [("a/0", "lib/a.jq"), ("open/1", "a text")]
        assert library.defines("open", 1)
        assert not library.defines("open", 0)

    def test_equal_sources_have_one_digest(self) -> None:
        files, functions = {"a": "def a: 1;"}, [_function("f", "1"), _function("g", "2")]
        library = build_library(files, functions)
        assert library.digest == build_library(files, functions[::-1]).digest
        assert library.digest != build_library(files, functions[:1]).digest
        assert build_library({}).digest == NO_LIBRARY.digest

    def test_a_name_in_a_file_and_in_a_text_is_refused_naming_both(self) -> None:
        with pytest.raises(JqLibraryError, match=r"f/1 is defined twice: in 'lib/a\.jq' and in a text"):
            build_library({"lib/a.jq": "def f(x): 1;"}, [_function("f", "1")])

    async def test_texts_in_any_order_compose_each_after_what_it_calls(self) -> None:
        texts = [_function("top", "mid($x) + 1"), _function("mid", "base * $x")]
        with pinned(build_library({"lib/a.jq": "def base: 10;"}, texts)):
            assert await run_jq_first("top(4)", None) == 41

    async def test_texts_that_call_each_other_are_refused_where_one_is_called(self) -> None:
        texts = [_function("f", "g($x)", "one"), _function("g", "f($x)", "two"), _function("fine", "$x")]
        with pinned(build_library({}, texts)):
            assert await run_jq_first("fine(3)", None) == 3
            with pytest.raises(JqLibraryError, match=r"f/1 \(one\) -> g/1 \(two\) -> f/1"):
                await run_jq_first("f(1)", None)

    async def test_a_text_that_cannot_be_read_is_refused_where_it_is_called(self) -> None:
        with (
            pinned(build_library({}, [_function("f", '"')])),
            pytest.raises(JqLibraryError, match=r"^calls f/1 of a text, which cannot be read: "),
        ):
            await compile_check("f(1)")

    async def test_a_text_that_does_not_compile_names_its_source(self) -> None:
        with (
            pinned(build_library({}, [_function("f", "$nowhere")])),
            pytest.raises(JqCompileError, match="at a text, def f/1, line 1"),
        ):
            await compile_check("f(1)")


def _reading(name: str, values: Mapping[str, object], source: str = "a text") -> FunctionText:
    """A function of no argument that gives the values it carries, by name."""
    return FunctionText(name, 0, f"def {name}: {{{', '.join(f'${key}' for key in values)}}};", source, values=values)


class TestTheValuesOfAFunction:
    def test_a_value_two_functions_give_with_unequal_content_is_refused_naming_both(self) -> None:
        one, other = _reading("f", {"held": {"a": 1}}, "one text"), _reading("g", {"held": {"a": 2}}, "another text")
        refusal = "^jq library value held is given twice with different content: in one text and in another text$"
        with pytest.raises(JqLibraryError, match=refusal):
            build_library({}, [one, other])
        with pytest.raises(JqLibraryError, match=refusal):
            build_library({}, [one]).with_functions([other])

    def test_a_value_two_functions_give_with_equal_content_is_bound_once(self) -> None:
        library = build_library(
            {}, [_reading("f", {"held": {"a": 1, "b": 2}}), _reading("g", {"held": {"b": 2, "a": 1}})]
        )
        assert library.compose("f, g", "").values == {"held": {"a": 1, "b": 2}}

    def test_a_program_carries_the_values_of_the_functions_it_reaches_alone(self) -> None:
        library = build_library({"a": "def a: f; def b: 1;"}, [_reading("f", {"one": 1}), _reading("g", {"two": 2})])
        carried = [library.compose(text, "").values for text in ("a", "a, g", "b")]
        assert carried == [{"one": 1}, {"one": 1, "two": 2}, {}]

    def test_the_digest_covers_the_content_of_the_values(self) -> None:
        def digest(**values: object) -> str:
            return build_library({}, [FunctionText("f", 0, "def f: 1;", "a text", values=values)]).digest

        assert digest(held={"a": 1, "b": 2}) == digest(held={"b": 2, "a": 1})
        others = (digest(), digest(other=1), digest(held=2), digest(held=True), digest(held=1.0))
        assert len({digest(held=1), *others}) == 6

    def test_values_are_equal_by_their_json(self) -> None:
        one, true, fraction = (_reading("f", {"held": value}) for value in (1, True, 1.0))
        assert len({one, true, fraction, _reading("f", {"held": 1})}) == 3
        for other in (true, fraction):
            assert one != other
            with pytest.raises(JqLibraryError, match="given twice with different content"):
                build_library({}, [one, replace(other, name="g")])

    def test_a_value_that_is_no_json_is_a_type_error(self) -> None:
        with pytest.raises(TypeError, match="not JSON serializable"):
            NO_LIBRARY.with_functions([_reading("f", {"held": object()})])

    async def test_a_file_s_def_that_calls_a_function_compiles_with_its_values(self) -> None:
        library = build_library({"a": "def a: f.held;"}, [_reading("f", {"held": 7})])
        assert await library_refusals(library, {"a"}) == []
        with pinned(library):
            assert await run_jq_first("a", None) == 7


class TestANameOfAFunctionsValue:
    """A variable under a reserved prefix of the library is a library function's own."""

    @staticmethod
    def _library(files: Mapping[str, str] | None = None, *functions: FunctionText) -> JqLibrary:
        return build_library(files or {}, functions, reserved_prefixes=("own_",))

    @pytest.mark.parametrize(
        ("program", "prelude"),
        [
            ("held, $own_value", ""),
            ('"\\($own_value)"', ""),
            ("1 as $own_value | 2", ""),
            ("f", "def f: $own_value;"),
            ("1", "def unused: $own_value;"),
            ("$own_value # continued \\\n", ""),
        ],
    )
    def test_a_program_or_a_prelude_that_names_one_is_refused(self, program: str, prelude: str) -> None:
        held = _reading("held", {"own_value": 1})
        refusal = r"^jq: \$own_value is a library function's value; a program cannot name it$"
        given = build_library({"a": "def a: 1;"}, reserved_prefixes=("own_",)).with_functions([held])
        viewed = build_library({}, [held], reserved_prefixes=("own_",), owners={}, readers={"a text": None})
        for library in (self._library({}, held), self._library(), given, viewed.view_of("alice")):
            with pytest.raises(JqCompileError, match=refusal):
                library.compose(program, prelude)

    async def test_the_refusal_comes_before_any_of_the_compile(self) -> None:
        with pinned(self._library()), pytest.raises(JqCompileError, match="a library function's value"):
            await compile_check("$own_value | $ENV", variables=("own_value",))

    def test_another_name_is_the_programs(self) -> None:
        library = self._library()
        assert library.compose("$owned, $x.own_value, .own_value, $an_own_value", "").values == {}
        assert build_library({}).compose("$own_value", "").prelude == ""

    @pytest.mark.parametrize("body", ["[$own_value]", '"costs $own_value"', "1 as $own_value | $own_value"])
    async def test_a_file_s_def_that_names_one_refuses_only_the_programs_that_reach_it(self, body: str) -> None:
        files = {
            "lib/a.jq": "def fine: 1; # $own_value",
            "lib/b.jq": f"def sound: 2;\ndef bad: {body};\ndef over: bad;",
        }
        refusal = (
            "jq library def bad/0 in 'lib/b.jq' names $own_value: the prefix 'own_' is reserved for the values of "
            "library functions"
        )
        library = self._library(files)
        with pinned(library):
            assert await run_jq_first("[fine, sound]", None) == [1, 2]
            for program in ("bad", "over"):
                with pytest.raises(JqCompileError) as refused:
                    await compile_check(program)
                assert str(refused.value) == refusal
        assert [str(one) for one in await library_refusals(library, set(files))] == [
            f"jq library file 'lib/b.jq', def bad/0 does not compile: {refusal}"
        ]

    async def test_a_function_that_names_one_its_values_do_not_give_refuses_only_the_programs_that_reach_it(
        self,
    ) -> None:
        held, other = _reading("held", {"own_value": 1}), _function("f", "[$own_value]", "another text")
        over = _function("over", "f($x)", "a third text")
        for library in (self._library({}, held, other, over), self._library().with_functions([held, other, over])):
            with pinned(library):
                assert await run_jq_first("held", None) == {"own_value": 1}
                for program in ("f(1)", "over(1)", "held, f(1)"):
                    with pytest.raises(JqCompileError) as refused:
                        await compile_check(program)
                    assert str(refused.value) == (
                        "jq library def f/1 in another text names $own_value: the prefix 'own_' is reserved for the "
                        "values of library functions"
                    )

    def test_a_program_that_cannot_be_read_is_refused_for_a_def_its_names_reach(self) -> None:
        library = self._library({"a": "def bad: $own_value; def fine: 1;"})
        assert library.compose('fine "', "").prelude == "def fine: 1;\n"
        with pytest.raises(JqCompileError, match=r"def bad/0 in 'a' names \$own_value"):
            library.compose('bad "', "")

    async def test_an_attachments_function_names_its_own_and_runs(self) -> None:
        functions = attachment_functions(
            state="t",
            template="one",
            path=[],
            declarations={"d": 1},
            parameters={"p": 2},
            programs={"n": "$declarations.d + $parameters.p"},
        )
        with pinned(build_library({}, functions, reserved_prefixes=("tjq_",))):
            assert await run_jq_first("tjq_t__one__n({})", None, variables={"states": {"t": {}}}) == 3

    async def test_a_value_that_is_no_unicode_is_refused_before_a_worker_sees_it(self) -> None:
        held = _reading("held", {"own_value": {"label": "\ud800"}})
        with one_compute_worker(), pinned(self._library()):
            worker = await compute_pool().run(os.getpid, timeout=30)
            with pytest.raises(TypeError, match="surrogates not allowed"):
                await compile_check("held", functions=[held])
            with pytest.raises(TypeError, match="surrogates not allowed"):
                await run_jq_bounded("held", None, limit=1, functions=[held])
            with pytest.raises(TypeError, match="surrogates not allowed"):
                await undefined_calls(["held"], [held])
            assert await compute_pool().run(os.getpid, timeout=30) == worker
        with pytest.raises(TypeError, match="surrogates not allowed"):
            self._library({}, held)

    def test_the_digest_covers_the_reserved_prefixes(self) -> None:
        files = {"a": "def a: 1;"}
        digests = {build_library(files, reserved_prefixes=given).digest for given in ((), ("own_",), ("tjq_",))}
        assert len(digests) == 3
        assert self._library().digest != NO_LIBRARY.digest


class TestTheWorkersLibrary:
    @pytest.fixture(autouse=True)
    def _no_held_library(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(jq_worker, "_library", None)

    def test_a_worker_asks_for_a_library_it_does_not_hold_and_keeps_the_one_it_is_handed(self) -> None:
        first, second = build_library({"a": "def a: 1;"}), build_library({"b": "def b: 1;"})
        with pytest.raises(LibraryNeeded) as asked:
            library_job(first.digest, undefined_calls_job, ["a"])
        assert asked.value.digest == first.digest
        assert library_job(first, undefined_calls_job, ["a"]) == [frozenset()]
        assert library_job(first.digest, undefined_calls_job, ["a", "b"]) == [frozenset(), {"b/0"}]
        library_job(second, undefined_calls_job, [])
        with pytest.raises(LibraryNeeded):
            library_job(first.digest, undefined_calls_job, ["a"])

    async def test_the_library_travels_once_to_a_worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[object] = []

        class _Here:
            async def run(self, job, library, *args, timeout):
                sent.append(library)
                return job(library, *args)

        monkeypatch.setattr(jq_util, "compute_pool", _Here)
        library = build_library({"a": "def a: 1;"})
        with pinned(library):
            for _ in range(2):
                source, files = await run_with_library(composed_source, JqProgram("a", "", ()))
                assert (source.prelude, files) == ("def a: 1;\n", {"a"})
        assert sent == [library.digest, library, library.digest]

    async def test_the_defs_of_the_files_are_compiled_many_in_one_job(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked: list[int] = []

        class _Here:
            async def run(self, run, library, job, *args, timeout):
                if job is refused_defs_job:
                    asked.append(len(args[0]))
                return run(library, job, *args)

        monkeypatch.setattr(jq_util, "compute_pool", _Here)
        monkeypatch.setattr(jq_util, "_JOB_DEFS", 100)
        chain = "\n".join(f"def c{n}: {f'c{n - 1}' if n else '1'};" for n in range(120))
        library = build_library(
            {
                "apart": "\n".join(f"def a{n}($x; $y): $x + {n};" for n in range(150)),
                "chained": chain,
                "other": "def other: a1(1; 2);",
                "unasked": "def unasked: nowhere;",
            }
        )
        library_job(library, undefined_calls_job, [])
        assert await library_refusals(library, {"apart", "chained", "other"}) == []
        # 100 of ``a``; the other 50 with ``c0`` to ``c49``; ``c50`` to ``c99``, the last reaching 100; each after it
        # alone, since it reaches more; ``other``.
        assert asked == [100, 100, 50, *[1] * 21]

    async def test_a_job_past_its_timeout_raises_the_budgets_error(self) -> None:
        refusal = r"undefined_calls_job exceeded 0\.001s"
        with one_compute_worker(), pinned(NO_LIBRARY), pytest.raises(JqBudgetExceededError, match=refusal):
            await run_with_library(undefined_calls_job, ["."] * 200_000, timeout=0.001)

    async def test_the_undefined_calls_of_many_texts_come_from_a_worker(self) -> None:
        with one_compute_worker(), pinned(build_library({"a": "def a: 1;"}, [_function("f", "1")])):
            assert await undefined_calls(
                ["a + f(1) | map(.x)", "f + gone(1; 2)", "def own: 1; own | splits(own)", '"open', "input_line_number"]
            ) == [frozenset(), {"f/0", "gone/2"}, frozenset(), None, frozenset()]
        assert await undefined_calls([]) == []

    async def test_functions_given_count_as_defined_for_that_call_alone(self) -> None:
        given = [_function("f", "nowhere"), FunctionText("g", 0, "def g: 1;", "a text")]
        with one_compute_worker(), pinned(build_library({"a": "def a: 1;"})):
            assert await undefined_calls(["a + f(1) + g", "f(1; 2) + gone", '"open'], given) == [
                frozenset(),
                {"f/2", "gone/0"},
                None,
            ]
            assert await undefined_calls(["a + f(1) + g"]) == [{"f/1", "g/0"}]


class TestTheFilesOfALibraryThatDoNotCompile:
    async def test_each_is_named_with_its_first_def_that_does_not(self) -> None:
        library = build_library(
            {
                "calls": "def calls: fine + broken;",
                "broken": "def also: $gone;\ndef broken: nowhere;\ndef fine: 1;",
                "sound": "def sound: fine;",
                "unread": ".a",
                "env": "def env_read: 1;\ndef sealed: $ENV;",
            }
        )
        refusals = [str(one) for one in await library_refusals(library, set(library.files))]
        assert [one.partition(": ")[0] for one in refusals] == [
            "jq library file 'unread' is not a run of top-level defs",
            "jq library file 'broken', def also/0 does not compile",
            "jq library file 'calls', def calls/0 does not compile",
            "jq library file 'env', def sealed/0 does not compile",
        ]
        assert "nowhere/0 is not defined at jq library file 'broken', def broken/0" in refusals[2]

    async def test_a_call_a_def_writes_that_is_not_defined_is_named_alone(self) -> None:
        library = build_library(
            {"inner": "def takes(f): def own: f; own | nowhere(1);", "outer": "def outer: fine | gone; def fine: 1;"}
        )
        assert [str(one) for one in await library_refusals(library, set(library.files))] == [
            "jq library file 'inner': nowhere/1 is not defined",
            "jq library file 'outer': gone/0 is not defined",
        ]

    async def test_a_def_that_cannot_be_read_is_named_apart_from_one_that_calls_it(self) -> None:
        library = build_library({"odd": "def odd: other::f;", "calls": "def calls: odd;"})
        assert [str(one) for one in await library_refusals(library, set(library.files))] == [
            "jq library file 'odd', def odd/0 cannot be read: a module reference '::'",
            "jq library file 'calls', def calls/0 does not compile: "
            "calls odd/0 of jq library file 'odd', which cannot be read: a module reference '::'",
        ]

    async def test_only_the_files_asked_for_are_compiled(self) -> None:
        library = build_library({"broken": "def broken: nowhere;", "unread": ".a", "sound": "def sound: 1;"})
        assert await library_refusals(library, {"sound"}) == []

    async def test_a_compile_past_the_budget_refuses_the_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def never(job: object, *_args: object) -> list[list[tuple[str, str, int]]]:
            if job is refused_defs_job:
                raise JqBudgetExceededError("jq refused_defs_job exceeded 10s; its worker was killed")
            return [[("a", "a", 0)]]

        monkeypatch.setattr(jq_util, "run_with_library", never)
        (refusal,) = await library_refusals(build_library({"a": "def a: 1;"}), {"a"})
        assert str(refusal) == (
            "jq library file 'a' does not compile: jq refused_defs_job exceeded 10s; its worker was killed"
        )

    def test_defs_too_many_for_one_program_are_compiled_in_parts(self) -> None:
        library = build_library({"a": "\n".join(f"def f{n}: {n};" for n in range(5000))})
        assert refused_defs_job(library, [(one.source, one.name, one.arity) for one in library.defs]) == []


def _attached(programs: dict[str, str], template: str = "one") -> list[FunctionText]:
    return attachment_functions(
        state="t", template=template, path=[template], declarations={}, parameters={}, programs=programs
    )


class TestTheFunctionsOfOneCall:
    """Functions handed with a call count as functions of the library for that call alone."""

    @pytest.mark.parametrize(
        ("files", "functions", "expression", "expected"),
        [
            pytest.param({}, _attached({"a": ".n"}), "tjq_t__one__a({})", 4, id="called"),
            pytest.param(
                {}, _attached({"a": "tjq_b({}) + 1", "b": ".n"}), "tjq_t__one__a({})", 5, id="calls-a-later-one"
            ),
            pytest.param(
                {"f": "def twice: . * 2;"},
                _attached({"a": ".n | twice"}),
                "tjq_t__one__a({})",
                8,
                id="calls-a-file-s-def",
            ),
            pytest.param(
                {"f": "def l: tjq_t__one__a({});"}, _attached({"a": ".n"}), "l", 4, id="called-by-a-file-s-def"
            ),
            pytest.param(
                {}, [*_attached({"a": ".n"}), _function("open", '"')], "tjq_t__one__a({})", 4, id="beside-an-unread-one"
            ),
        ],
    )
    async def test_the_call_runs_as_over_the_library_that_has_them_and_leaves_nothing_behind(
        self, files: dict[str, str], functions: list[FunctionText], expression: str, expected: int
    ) -> None:
        variables = {"states": {"t": {"one": {"n": 4}}}}
        with one_compute_worker(), pinned(build_library(files)):
            await compile_check(expression, variables=variables, functions=functions)
            assert await run_jq_bounded(expression, {}, 1, variables=variables, functions=functions) == [expected]
            with pytest.raises(JqCompileError, match="is not defined"):
                await compile_check(expression, variables=variables)
            with pytest.raises(JqCompileError, match="is not defined"):
                await run_jq_bounded(expression, {}, 1, variables=variables)
        with one_compute_worker(), pinned(build_library(files, functions)):
            assert await run_jq_bounded(expression, {}, 1, variables=variables) == [expected]

    async def test_a_program_is_compiled_anew_with_other_functions(self) -> None:
        with one_compute_worker(), pinned(build_library({"a": "def a: 1;"})):
            for body in ("$x + a", "$x + 2", "$x + a"):
                expected = 5 if body == "$x + 2" else 4
                assert await run_jq_bounded("f(3)", None, 1, functions=[_function("f", body)]) == [expected]

    async def test_a_function_the_library_or_the_call_has_already_is_refused_as_an_attach_is(self) -> None:
        given = _function("f", "$x", "template 'two' on state 't'")
        held = _function("f", "1", "template 'one' on state 't'")
        for library, functions in ((build_library({}, [held]), [given]), (NO_LIBRARY, [held, given])):
            with pytest.raises(JqLibraryError) as built:
                build_library({}, [held, given])
            for call in (
                compile_check("f(1)", functions=functions),
                run_jq_bounded("f(1)", None, 1, functions=functions),
                undefined_calls(["f(1)"], functions),
            ):
                with pinned(library), pytest.raises(JqLibraryError) as refused:
                    await call
                assert str(refused.value) == str(built.value)

    async def test_the_worker_keeps_the_library_it_holds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[object] = []

        class _Here:
            async def run(self, job, library, *args, timeout):
                sent.append(library)
                return job(library, *args)

        monkeypatch.setattr(jq_util, "compute_pool", _Here)
        library = build_library({"a": "def a: 1;"})
        library_job(library, undefined_calls_job, [])
        with pinned(library):
            await compile_check("a + f(1)", functions=[_function("f", "$x")])
            assert await undefined_calls(["a + f(1)"], [_function("f", "$x")]) == [frozenset()]
            await compile_check("a + 1")
        assert sent == [library.digest] * 3
