"""The worker side of the jq seam, run in-process: program shape, the compiled-program cache, the jobs."""

import json
import traceback

import pytest
from pydantic import ValidationError
from tai42_contract.jq_library import FunctionText

from tai42_kit.compute.job import pack, run_job
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data import jq_worker
from tai42_kit.utils.data.jq_errors import JqCacheBoundError, JqCompileError, JqEvaluationError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, build_library
from tai42_kit.utils.data.jq_reads import prelude_defs
from tai42_kit.utils.data.jq_worker import (
    ComposedDef,
    JqProgram,
    JqSource,
    compile_and_evaluate_job,
    compile_job,
    envelope,
    evaluate_cached_job,
    library_job,
)

from ._compiled_source import compiled
from .jq_library_of_size import sized_library


def _compile(expression: str, prelude: str = "", variables: tuple[str, ...] = ()):
    return compiled(JqSource(expression, prelude, variables))


# A count past every value any program in this module emits, for a run that takes them all.
_EVERY_VALUE = 1_000_000


def _first(program, data, variables=None):
    """Evaluate a compiled program over an envelope that takes one value, and read its first value."""
    return json.loads(program.input(envelope(data, variables, 1)).first())


def _all(program, data, variables=None):
    """Evaluate a compiled program over an envelope that takes every value, and read them all."""
    return [json.loads(text) for text in program.input(envelope(data, variables, _EVERY_VALUE)).all()]


def _text(data, variables=None, count: int = 1) -> str:
    return json.dumps(envelope(data, variables, count))


def _compile_job(key, program, library=NO_LIBRARY) -> None:
    compile_job(library, key, program)


def _evaluate(key, program, text):
    """The values of a program sent with its evaluation, composed with no library."""
    values, _files = compile_and_evaluate_job(NO_LIBRARY, key, program, text)
    return values


def _cached(key, text):
    """The values of the program cached under ``key``, or ``None`` when none is."""
    outcome = evaluate_cached_job(key, text)
    return None if outcome is None else outcome[0]


@pytest.fixture
def compiles(monkeypatch):
    """Every program text handed to ``jq.compile``, in order."""
    import jq

    seen: list[str] = []
    real = jq.compile

    def _counting(source, *args, **kwargs):
        seen.append(source)
        return real(source, *args, **kwargs)

    monkeypatch.setattr(jq, "compile", _counting)
    return seen


@pytest.fixture
def bound(monkeypatch):
    """The named arguments each ``jq.compile`` is given, in order."""
    import jq

    seen: list[object] = []
    real = jq.compile

    def _noting(source, args=None):
        seen.append(args)
        return real(source, args=args)

    monkeypatch.setattr(jq, "compile", _noting)
    return seen


class TestCompileJq:
    def test_compiles_and_evaluates(self):
        assert _first(_compile(".a"), {"a": 42}) == 42

    def test_array_iteration(self):
        assert _all(_compile(".[] | .n"), [{"n": 1}, {"n": 2}]) == [1, 2]

    def test_invalid_expression_raises(self):
        with pytest.raises(ValueError, match="syntax error"):
            _compile("this is (not valid")

    def test_binds_named_variables(self):
        assert _first(_compile(".a + $extra.b", variables=("extra",)), {"a": 1}, {"extra": {"b": 4}}) == 5

    def test_an_undeclared_variable_is_refused(self):
        with pytest.raises(ValueError, match=r"\$limit is not defined"):
            _compile(".a <= $limit")

    @pytest.mark.parametrize("name", ["__in", "ENV", "__loc__"])
    def test_a_reserved_variable_name_is_refused(self, name):
        with pytest.raises(ValueError, match="reserved"):
            _compile(".", variables=(name,))

    def test_the_paren_escape_is_refused(self):
        for prelude in ("", "def a: 1;"):
            with pytest.raises(ValueError, match="syntax error"):
                _compile(".a) | (.b", prelude)


class TestEnvGuard:
    # jq's ``env``/``$ENV`` read the whole process environment; the guard seals
    # both without breaking any legitimate ``.env``/``{env: …}`` usage.

    def test_env_variable_rejected_at_compile(self):
        for expr in ("$ENV.CANARY", '"\\($ENV.CANARY)"', ". as $ENV | ."):
            with pytest.raises(ValueError, match=r"\$ENV is disabled"):
                _compile(expr)

    def test_user_def_referencing_env_variable_rejected(self):
        with pytest.raises(ValueError, match=r"\$ENV is disabled"):
            _compile("def env: $ENV; env")

    def test_env_variable_in_prelude_rejected(self):
        with pytest.raises(ValueError, match=r"\$ENV is disabled"):
            _compile(".x", prelude="def leak: $ENV;")


class TestHaltBuiltins:
    # ``halt`` ends the program's stream with no further value; ``halt_error`` fails the
    # evaluation with its input as the message, a string as written, anything else as compact JSON.

    def test_halt_error_raises_its_string_input(self):
        with pytest.raises(ValueError, match=r"^x$"):
            _first(_compile('"x" | halt_error'), None)

    @pytest.mark.parametrize(
        ("expression", "message"),
        [
            ('"x" | halt_error', "x"),
            ("{a: 1} | halt_error(3)", '{"a":1}'),
            ('"v" | halt_error', "v"),
            ("null | halt_error", "null"),
            ('1 | halt_error("x")', "halt_error/1: number required"),
        ],
    )
    def test_halt_error_raises_an_evaluation_error(self, expression, message):
        with pytest.raises(JqEvaluationError) as exc:
            _evaluate("k", JqProgram(expression, "", ()), _text(None))
        assert str(exc.value) == message

    @pytest.mark.parametrize(
        ("expression", "count", "values"),
        [
            ("1, 2, halt, 3", 3, [1, 2]),
            ("1, 2, halt, 3", 2, [1, 2]),
            ("halt", 3, []),
            ("def stop: halt; 1, stop, 2", 3, [1]),
        ],
    )
    def test_halt_ends_the_stream(self, expression, count, values):
        assert _evaluate("k", JqProgram(expression, "", ()), _text(None, count=count)) == values

    def test_an_author_try_catches_halt_error(self):
        assert _all(_compile('try ("x" | halt_error) catch "caught"'), None) == ["caught"]

    def test_an_author_definition_and_a_field_named_halt_are_untouched(self):
        assert _all(_compile("def halt: 42; halt"), None) == [42]
        assert _all(_compile(".halt"), {"halt": 7}) == [7]


class TestEnvelopeSealed:
    # ``$__in`` is the binding mechanism's envelope; a program or a prelude def that
    # names it is refused before the compile, so channel data reaches a program
    # only as ``.`` and variables only as their own ``$name``.

    @pytest.mark.parametrize("expr", ["$__in.d", '"\\($__in.d)"', ". as $__in | .", "$__in"])
    def test_an_expression_naming_the_envelope_is_refused(self, expr):
        with pytest.raises(ValueError, match=r"\$__in is reserved"):
            _compile(expr)

    def test_a_prelude_def_naming_the_envelope_is_refused(self):
        with pytest.raises(ValueError, match=r"\$__in is reserved"):
            _compile("f", prelude="def f: $__in.d;")


class TestPrelude:
    # The prelude is a run of ``def …;`` declarations compiled ahead of the
    # expression so the expression may call them.

    def test_prelude_def_callable_from_expression(self):
        assert _first(_compile("double(.a)", prelude="def double($x): $x * 2;"), {"a": 21}) == 42

    def test_prelude_def_calling_a_sibling_def(self):
        # A prelude def may call an earlier sibling def by its bare name.
        assert _first(_compile(".x + two", prelude="def one: 1;\ndef two: one + one;"), {"x": 40}) == 42

    def test_prelude_def_placed_after_guard_still_evaluates(self):
        # The prelude lands after the guard's ``{} as $ENV | `` and the variable
        # bindings; a def there must still resolve and evaluate.
        assert _first(_compile("greet", prelude='def greet: "hi";'), None) == "hi"

    def test_prelude_def_reads_a_bound_variable_inside_map(self):
        # A prelude def, defined after the variable bindings, reads a bound variable
        # even inside ``map(...)`` where ``.`` is rebound to each item.
        program = _compile("shift", prelude="def shift: map(. + $bump);", variables=("bump",))
        assert _first(program, [1, 2, 3], {"bump": 10}) == [11, 12, 13]

    def test_author_line_number_preserved_despite_prelude(self):
        # An expression whose only syntax error sits on its own line 3 reports
        # line 3 — the prelude's lines are subtracted back out of the message.
        prelude = "def a: 1;\ndef b: 2;\ndef c: 3;\ndef d: 4;"
        expr = ".a |\n.b |\n.c d"
        with pytest.raises(ValueError, match="syntax error") as bare:
            _compile(expr)
        assert "line 3" in str(bare.value)
        with pytest.raises(ValueError, match="syntax error") as shifted:
            _compile(expr, prelude=prelude)
        assert "line 3" in str(shifted.value)
        assert "line 7" not in str(shifted.value)

    def test_prelude_without_trailing_newline_keeps_line_arithmetic(self):
        # A prelude that does not end in a newline is normalised so the
        # expression's first line is still line 1 for error reporting.
        with pytest.raises(ValueError, match="syntax error") as exc:
            _compile(".a\n.b c", prelude="def a: 1;\ndef b: 2;")
        assert "line 2" in str(exc.value)


# Under the count of defs one library def may reach, and five such chains over the 4,095 jq takes in one program.
_DEFS_OF_A_CHAIN = 900
_LIBRARY = build_library({"lib/a.jq": "def base: 5;\ndef scaled($by; f): base * $by + f;", "lib/b.jq": "def other: 0;"})


def _composed(expression: str, prelude: str = "", variables: tuple[str, ...] = ()) -> JqSource:
    composition = _LIBRARY.compose(expression, prelude)
    return JqSource(expression, composition.prelude, variables, composition.library, composition.own)


class TestTheOneCompile:
    """The author's text compiles bounded, which accepts or refuses it; a refused one compiles bare for its error."""

    def test_an_accepted_program_compiles_once_bounded(self, compiles):
        program = compiled(_composed("scaled($n; own)", "def own: 1;", ("n",)))
        assert _all(program, None, {"n": 2}) == [11]
        (bounded,) = compiles
        text = "def base: 5;\ndef scaled($by; f): base * $by + f;\ndef own: 1;\nscaled($n; own)"
        assert bounded.startswith("label $__halt | def halt:")
        assert "limit(.n; (" in bounded
        assert f"| \n{text}\n" in bounded

    def test_a_refused_program_compiles_again_bare(self, compiles):
        with pytest.raises(JqCompileError, match=r"\$nope is not defined at <top-level>, line 1, column 6\n"):
            _compile(".a + $nope", "def f: 1;", ("n",))
        assert ["limit(" in text for text in compiles] == [True, False]

    @pytest.mark.parametrize("program", ["(base | .a) | (.b)) | (.c", "1)) , ((range(5)", "1)), 2, ((3", "1; 2"])
    def test_text_that_closes_the_bound_is_refused(self, compiles, program):
        with pytest.raises(JqCompileError) as exc:
            compiled(_composed(program))
        assert "at <top-level>, line 1, column" in str(exc.value)
        assert ["limit(" in text for text in compiles] == [True, False]

    @pytest.mark.parametrize("program", [". as $x", "label $out", ". as [$a] ?//"])
    def test_text_the_end_of_the_bound_would_complete_is_refused(self, program):
        with pytest.raises(JqCompileError, match="syntax error"):
            _compile(program)

    def test_a_program_of_more_defs_than_jq_takes_is_refused(self, compiles):
        chains = 5
        files = {
            f"lib/{name}.jq": "".join(
                f"def {name}{n}: {f'{name}{n - 1}' if n else '1'};\n" for n in range(_DEFS_OF_A_CHAIN)
            )
            for name in "abcde"[:chains]
        }
        program = ", ".join(f"{name}{_DEFS_OF_A_CHAIN - 1}" for name in "abcde"[:chains])
        composition = build_library(files).compose(program, "")
        assert len(composition.library) == chains * _DEFS_OF_A_CHAIN
        with pytest.raises(JqCompileError) as exc:
            compiled(JqSource(program, composition.prelude, (), composition.library))
        assert str(exc.value) == (
            "too many function parameters or local function definitions (max 4095)\njq: 1 compile error"
        )
        assert "label $__halt" not in str(exc.value)
        assert len(compiles) == 2

    def test_a_bounded_compile_that_fails_after_the_bare_one_is_a_fault_of_the_wrapping(self, monkeypatch):
        monkeypatch.setattr(jq_worker, "_BOUND_CLOSE", "\n\n) | tojson")
        with pytest.raises(RuntimeError, match="the bounded form of a program that compiles bare does not compile"):
            _compile(".a")

    def test_an_error_in_a_composed_def_of_the_callers_prelude_names_the_def(self):
        source = _composed("base, bad", 'def fine: "one\ntwo";\ndef bad: "one\ntwo", fine, $nope;')
        with pytest.raises(JqCompileError, match=r"\$nope is not defined at <prelude>, def bad/0, line 2, column"):
            compiled(source)

    def test_a_library_def_that_does_not_compile_is_named(self, compiles):
        prelude = 'def fine: "one\ntwo";\ndef broken: missing;'
        library = (
            ComposedDef(1, 2, "jq library file 'lib/a.jq'", "fine/0"),
            ComposedDef(3, 1, "jq library file 'lib/x.jq'", "broken/0"),
        )
        with pytest.raises(
            JqCompileError,
            match=r"missing/0 is not defined at jq library file 'lib/x\.jq', def broken/0, line 1, column",
        ):
            compiled(JqSource("fine, broken", prelude, (), library))
        assert len(compiles) == 2

    @pytest.mark.parametrize(("body", "message"), [("$ENV", r"\$ENV is disabled"), ("$__in", r"\$__in is reserved")])
    def test_a_library_def_naming_a_sealed_variable_is_refused_before_any_compile(self, compiles, body, message):
        leak = ComposedDef(1, 1, "jq library file 'lib/x.jq'", "leak/0")
        with pytest.raises(JqCompileError, match=message):
            compiled(JqSource("leak", f"def leak: {body};", (), (leak,)))
        assert compiles == []

    def test_a_trailing_comment_and_a_continued_comment_compile(self):
        for expression in (".a # c", ".a # c \\"):
            assert _all(_compile(expression), {"a": 1}) == [1]

    def test_an_author_label_is_scoped_inside_the_bound(self):
        assert _all(_compile("label $out | .a, break $out"), {"a": 1}) == [1]

    def test_the_authors_variable_named_like_the_count_key_reads_its_own_value(self):
        assert _all(_compile(".a + $n", variables=("n",)), {"a": 1}, {"n": 10}) == [11]


# A string an author continues on the next line, which jq reads as a bad escape: a backslash before a line break.
_CONTINUED_STRING = 'if .size > 17 then "above the limit, \\\nsend an alert" else "ok" end'


class TestCompileErrorMessage:
    """A compile error names the author's own line and column and quotes no line of the program."""

    @pytest.mark.parametrize(
        ("expression", "prelude", "variables", "message"),
        [
            (
                "this is (not valid",
                "",
                (),
                "jq: error: syntax error, unexpected IDENT, expecting end of file at <top-level>, line 1, column 6\n"
                "jq: 1 compile error",
            ),
            (
                ". |",
                "",
                (),
                "jq: error: syntax error, unexpected end of file at <top-level>, line 1, column 3\njq: 1 compile error",
            ),
            (
                ".a |\n.b |\n.c d",
                "def a: 1;\ndef b: 2;\ndef c: 3;\ndef d: 4;",
                (),
                "jq: error: syntax error, unexpected IDENT, expecting end of file at <top-level>, line 3, column 4\n"
                "jq: 1 compile error",
            ),
            (
                ".a + $nope",
                "",
                (),
                "jq: error: $nope is not defined at <top-level>, line 1, column 6\njq: 1 compile error",
            ),
            (
                ".a + $nope",
                "def a: 1;",
                ("x",),
                "jq: error: $nope is not defined at <top-level>, line 1, column 6\njq: 1 compile error",
            ),
        ],
    )
    def test_an_expression_error_names_the_expression_line_and_column(self, expression, prelude, variables, message):
        with pytest.raises(ValueError, match="jq: 1 compile error") as exc:
            _compile(expression, prelude, variables)
        assert str(exc.value) == message

    @pytest.mark.parametrize(
        ("prelude", "message"),
        [
            (
                "def f: ;",
                "jq: error: syntax error, unexpected ';' at <prelude>, line 1, column 8\njq: 1 compile error",
            ),
            (
                "def g: 1;\ndef f: ;",
                "jq: error: syntax error, unexpected ';' at <prelude>, line 2, column 8\njq: 1 compile error",
            ),
        ],
    )
    def test_a_prelude_error_names_the_prelude_line_and_column(self, prelude, message):
        with pytest.raises(ValueError, match="jq: 1 compile error") as exc:
            _compile(".", prelude, ("x",))
        assert str(exc.value) == message

    def test_an_error_in_a_prelude_def_of_several_lines_names_the_line_and_column_typed(self):
        with pytest.raises(JqCompileError) as exc:
            compiled(_composed("f", "# note\ndef f:\n  .a\n  | $nope;"))
        assert str(exc.value) == (
            "jq: error: $nope is not defined at <prelude>, def f/0, line 3, column 5\njq: 1 compile error"
        )

    @pytest.mark.parametrize("prelude", ["", "def f: 1;"])
    @pytest.mark.parametrize("expression", ["", "   ", "\n\t"])
    def test_an_empty_expression_is_refused(self, expression, prelude):
        with pytest.raises(JqCompileError) as exc:
            _compile(expression, prelude, ("x",))
        assert str(exc.value) == 'jq: the expression is empty (try ".")'

    def test_a_directive_is_jqs_own_syntax_error_on_the_authors_line(self):
        with pytest.raises(JqCompileError) as exc:
            _compile("module {a:1}; .")
        assert str(exc.value) == (
            "jq: error: syntax error, unexpected module at <top-level>, line 1, column 1\njq: 1 compile error"
        )

    @pytest.mark.parametrize(
        ("expression", "token"),
        [('include "nope"; .', "include"), ('import "nope" as n; .', "import")],
    )
    def test_an_include_or_import_directive_is_refused_by_jqs_grammar(self, expression, token):
        with pytest.raises(JqCompileError, match=f"unexpected {token} at <top-level>, line 1, column 1\n"):
            _compile(expression)

    def test_a_location_written_in_the_authors_text_is_not_read_as_the_errors(self):
        expression = '"at <top-level>, line 1, column 5:" | $nope'
        with pytest.raises(JqCompileError) as exc:
            _compile(expression, "def f: 1;")
        assert str(exc.value) == (
            "jq: error: $nope is not defined at <top-level>, line 1, column 39\njq: 1 compile error"
        )

    def test_an_error_after_a_two_line_prelude_names_the_expression_line(self):
        with pytest.raises(JqCompileError) as exc:
            _compile(".a |\n.b |\n.c |", "def f: 1;\ndef g: 2;")
        assert str(exc.value) == (
            "jq: error: syntax error, unexpected end of file at <top-level>, line 3, column 4\njq: 1 compile error"
        )

    def test_a_string_jq_cannot_read_is_told_by_its_bad_escape_alone(self):
        with pytest.raises(JqCompileError) as exc:
            _compile('"marker \\q 17"')
        assert str(exc.value) == (
            "jq: error: Invalid escape at line 1, column 4 (while parsing '\"\\q\"') at <top-level>, line 1, column 9\n"
            "jq: 1 compile error"
        )

    @pytest.mark.parametrize(
        ("source", "place"),
        [
            (JqSource(_CONTINUED_STRING, "", ()), "<top-level>, line 1, column 38"),
            (JqSource(f".a |\n.b |\n{_CONTINUED_STRING}", "", ()), "<top-level>, line 3, column 38"),
            (JqSource("f", f"def f: {_CONTINUED_STRING};\n", ()), "<prelude>, line 1, column 45"),
            (
                JqSource(
                    "f",
                    f"def f: {_CONTINUED_STRING};\n",
                    (),
                    (ComposedDef(1, 2, "jq library file 'private.jq'", "f/0"),),
                ),
                "jq library file 'private.jq', def f/0, line 1, column 45",
            ),
        ],
    )
    def test_a_string_continued_by_a_backslash_is_told_by_its_escape_and_place_alone(self, source, place):
        with pytest.raises(JqCompileError) as exc:
            compiled(source)
        assert str(exc.value) == (
            f"jq: error: Invalid escape at line 2, column 1 (while parsing '\"\\\n\"') at {place}\njq: 1 compile error"
        )
        assert "above the limit" not in str(exc.value)

    def test_every_error_whose_cause_holds_a_line_break_is_located(self):
        with pytest.raises(JqCompileError) as exc:
            _compile('"x\\\n" | nosuch | "y\\\n"')
        cause = "jq: error: Invalid escape at line 2, column 1 (while parsing '\"\\\n\"')"
        assert str(exc.value) == (
            f"{cause} at <top-level>, line 1, column 3\n{cause} at <top-level>, line 2, column 16\njq: 2 compile errors"
        )

    def test_an_error_jq_gives_no_place_is_its_cause_alone(self):
        parameters = ";".join(f"a{n}" for n in range(4100))
        arguments = ";".join("1" for _ in range(4100))
        with pytest.raises(JqCompileError) as exc:
            _compile(f"def f({parameters}): 1; f({arguments})")
        assert str(exc.value) == (
            "jq: error: too many function parameters or local function definitions (max 4095)\njq: 1 compile error"
        )

    def test_an_error_text_of_another_shape_is_a_fault_that_holds_nothing_of_it(self, monkeypatch):
        import jq

        def _refuse(source, args):
            raise ValueError("jq: error: x at <top-level>, line 2, column 1:\n  marker 17\njq: 1 compile error")

        monkeypatch.setattr(jq, "compile", _refuse)
        with pytest.raises(RuntimeError, match="not of the shape the kit reads") as exc:
            _compile(".a")
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None
        assert "marker 17" not in "".join(traceback.format_exception(exc.value))

    def test_a_library_defs_error_names_its_file_and_def_and_holds_nothing_of_its_text(self):
        prelude = 'def hidden: if . then "marker 17" else base end;\n'
        library = (ComposedDef(1, 1, "jq library file 'private.jq'", "hidden/0"),)
        with pytest.raises(JqCompileError) as exc:
            compiled(JqSource("hidden", prelude, (), library))
        assert str(exc.value) == (
            "jq: error: base/0 is not defined at jq library file 'private.jq', def hidden/0, line 1, column 40\n"
            "jq: 1 compile error"
        )

    def test_a_library_defs_error_carries_nothing_of_its_text_in_its_chain(self):
        library = (ComposedDef(1, 1, "jq library file 'private.jq'", "hidden/0"),)
        source = JqSource("hidden", 'def hidden: if . then "marker 17" else base end;\n', (), library)
        with pytest.raises(JqCompileError) as exc:
            compiled(source)
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None
        assert "marker 17" not in "".join(traceback.format_exception(exc.value))

    def test_a_compile_jobs_traceback_holds_nothing_of_a_library_defs_text(self):
        library = build_library({"private.jq": 'def hidden: if . then "marker 17" else base end;'})
        outcome = run_job(pack(compile_job, (library, "k", JqProgram("hidden", "", ()))))
        assert outcome.traceback is not None
        assert "jq library file 'private.jq', def hidden/0, line 1" in outcome.traceback
        assert "marker 17" not in outcome.traceback

    def test_every_error_of_a_program_is_located(self):
        with pytest.raises(JqCompileError) as exc:
            _compile("$a | $b")
        message = str(exc.value)
        assert "jq: error: $a is not defined at <top-level>, line 1, column 1\n" in message
        assert "jq: error: $b is not defined at <top-level>, line 1, column 6\n" in message
        assert message.endswith("jq: 2 compile errors")

    @pytest.mark.parametrize(("expression", "prelude"), [('1\x00 | error("x")', ""), (".", "def f: 1;\x00")])
    def test_a_nul_character_is_refused(self, expression, prelude):
        with pytest.raises(JqCompileError) as exc:
            _compile(expression, prelude)
        assert str(exc.value) == "jq: the program contains a NUL character (U+0000), which jq cannot compile"

    def test_a_lone_surrogate_is_refused_at_its_offset(self):
        with pytest.raises(JqCompileError) as exc:
            _compile('"\ud800"')
        assert str(exc.value) == "jq: the program is not valid Unicode text at offset 1: surrogates not allowed"

    def test_a_lone_surrogates_refusal_carries_nothing_of_the_program_in_its_chain(self):
        expression = '"marker 17 \ud800"'
        with pytest.raises(JqCompileError) as exc:
            _compile(expression)
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None
        assert "marker 17" not in "".join(traceback.format_exception(exc.value))

    def test_a_lone_surrogate_in_the_prelude_is_located_in_the_authors_text(self):
        with pytest.raises(JqCompileError) as exc:
            _compile(".", 'def f: "\udc00";')
        assert str(exc.value) == "jq: the program is not valid Unicode text at offset 8: surrogates not allowed"

    @pytest.mark.parametrize("name", ["a-b", "1st", "caf\u00e9", ""])
    def test_a_variable_name_that_is_not_a_jq_identifier_is_refused(self, name):
        with pytest.raises(JqCompileError, match="are not jq identifiers") as exc:
            _compile(".", "", (name,))
        assert "$__in" not in str(exc.value)

    def test_a_keyword_is_a_bindable_variable_name(self):
        assert _first(_compile("$if", "", ("if",)), None, {"if": 1}) == 1


class TestJobs:
    def test_an_evaluation_under_an_unknown_digest_reports_the_miss(self):
        assert _cached("k-unknown", _text({"a": 1})) is None

    def test_a_miss_compiles_caches_and_evaluates(self, compiles):
        assert _evaluate("k", JqProgram(".a", "", ()), _text({"a": 1})) == [1]
        assert _cached("k", _text({"a": 2})) == [2]
        assert len(compiles) == 1

    def test_same_names_different_values_reuse_one_compile(self, compiles):
        source = JqProgram(".a + $bump", "", ("bump",))
        assert _evaluate("k", source, _text({"a": 1}, {"bump": 10})) == [11]
        assert _cached("k", _text({"a": 5}, {"bump": 100})) == [105]
        assert len(compiles) == 1

    def test_a_cached_program_is_not_recompiled_when_its_source_arrives_again(self, compiles):
        _compile_job("k", JqProgram(".hit", "", ()))
        _compile_job("k", JqProgram(".hit", "", ()))
        assert _evaluate("k", JqProgram(".hit", "", ()), _text({"hit": 3})) == [3]
        assert len(compiles) == 1

    def test_a_compile_job_raises_the_compile_error_and_caches_nothing(self):
        with pytest.raises(ValueError, match="syntax error"):
            _compile_job("k", JqProgram("this is (not valid", "", ()))
        assert _cached("k", _text(None)) is None

    def test_the_count_bounds_the_values_taken_lazily(self):
        # A 100M-value stream under count 2 yields two values without materializing the rest.
        assert _evaluate("k", JqProgram("range(100000000)", "", ()), _text(None, count=2)) == [0, 1]

    def test_a_run_that_stops_early_never_resumes_the_program(self):
        # The second value raises; a run that takes one value stops before the program reaches it.
        source = JqProgram('.[] | if . == 2 then error("boom") else . end', "", ())
        assert _evaluate("k", source, _text([1, 2])) == [1]

    def test_a_run_takes_every_value_up_to_the_count(self):
        assert _evaluate("k", JqProgram(".[]", "", ()), _text([1, 2, 3], count=5)) == [1, 2, 3]

    def test_an_empty_stream_is_the_empty_list(self):
        assert _evaluate("k", JqProgram(".[]", "", ()), _text([])) == []

    def test_an_authored_error_is_an_evaluation_error_with_its_text(self):
        with pytest.raises(JqEvaluationError) as exc:
            _evaluate("k", JqProgram('error("boom")', "", ()), _text(None))
        assert str(exc.value) == "boom"

    def test_a_runtime_type_error_is_an_evaluation_error_in_jqs_words(self):
        _compile_job("k", JqProgram(".a", "", ()))
        with pytest.raises(JqEvaluationError) as exc:
            _cached("k", _text(1))
        assert str(exc.value) == 'Cannot index number with string ("a")'


def _bound_cache_to(monkeypatch, weight: int) -> None:
    """Start the worker's compiled cache afresh, bounded to ``weight``."""
    monkeypatch.setenv("JQ_COMPILED_CACHE_BYTES", str(weight))
    reset_all_settings()


def _weight(source: JqProgram) -> int:
    """The weight ``source`` takes in a fresh compiled cache; the cache is dropped again after."""
    reset_all_settings()
    _compile_job("weighed", source)
    weight = jq_worker._compiled_cache().currsize
    reset_all_settings()
    return int(weight)


class TestCompiledCacheBound:
    """The worker's compiled cache holds programs weighing at most ``JQ_COMPILED_CACHE_BYTES`` together."""

    def test_a_programs_weight_is_a_fixed_part_and_a_factor_of_its_bounded_texts_utf8_length(self, compiles):
        _compile_job("k", JqProgram('"héllo ✓"', "", ()))
        bounded = compiles[-1]
        assert len(bounded.encode("utf-8")) > len(bounded)
        assert jq_worker._compiled_cache().currsize == 4096 + 28 * len(bounded.encode("utf-8"))

    def test_the_least_recently_used_program_leaves_a_cache_over_its_bytes(self, monkeypatch, compiles):
        a, b = JqProgram('"a"', "", ()), JqProgram('"b" | ascii_downcase', "", ())
        _bound_cache_to(monkeypatch, _weight(a) + _weight(b) - 1)
        _compile_job("a", a)
        _compile_job("b", b)
        assert _cached("a", _text(None)) is None
        assert _cached("b", _text(None)) == ["b"]
        compiles.clear()
        assert _evaluate("a", a, _text(None)) == ["a"]
        assert len(compiles) == 1
        assert _cached("b", _text(None)) is None

    def test_a_hit_makes_a_program_the_most_recently_used(self, monkeypatch):
        a, b, c = JqProgram('"a"', "", ()), JqProgram('"b"', "", ()), JqProgram('"c"', "", ())
        _bound_cache_to(monkeypatch, _weight(a) + _weight(b) + _weight(c) - 1)
        _compile_job("a", a)
        _compile_job("b", b)
        assert _cached("a", _text(None)) == ["a"]
        _compile_job("c", c)
        assert _cached("b", _text(None)) is None
        assert _cached("a", _text(None)) == ["a"]
        assert _cached("c", _text(None)) == ["c"]

    @pytest.mark.parametrize("job", ["compile", "compile_and_evaluate"])
    def test_a_program_heavier_than_the_whole_bound_is_refused_before_any_compile(self, monkeypatch, compiles, job):
        small, large = JqProgram('"s"', "", ()), JqProgram('"' + "x" * 4096 + '"', "", ())
        large_weight = _weight(large)
        bound = _weight(small) + 28 * 1024
        _bound_cache_to(monkeypatch, bound)
        _compile_job("small", small)
        held = jq_worker._compiled_cache().currsize
        compiles.clear()
        jobs = {
            "compile": lambda: _compile_job("large", large),
            "compile_and_evaluate": lambda: _evaluate("large", large, _text(None)),
        }
        with pytest.raises(JqCacheBoundError) as exc:
            jobs[job]()
        assert str(exc.value) == (
            f"jq program takes about {large_weight} bytes of memory compiled, over JQ_COMPILED_CACHE_BYTES={bound}; "
            "raise the bound or shrink the program"
        )
        assert compiles == []
        assert jq_worker._compiled_cache().currsize == held
        assert _cached("large", _text(None)) is None
        assert _cached("small", _text(None)) == ["s"]

    def test_the_bound_bounds_the_count_of_small_programs(self, monkeypatch):
        sources = [JqProgram(f'"{"p" * 200}" | {n} | tostring', "", ()) for n in range(1000, 1600)]
        weight = _weight(sources[0])
        bound = 2 * 1024 * 1024
        _bound_cache_to(monkeypatch, bound)
        cache = None
        for n, source in enumerate(sources):
            _compile_job(f"k{n}", source)
            cache = jq_worker._compiled_cache()
            assert cache.currsize <= bound
            assert len(cache) <= bound // weight
        assert cache is not None
        assert len(cache) == bound // weight
        assert _cached("k0", _text(None)) is None
        assert _cached(f"k{len(sources) - 1}", _text(None)) == ["1599"]

    def test_the_cache_holds_384_mib_by_default(self):
        _compile_job("k", JqProgram("1", "", ()))
        assert jq_worker._compiled_cache().maxsize == 384 * 1024 * 1024

    @pytest.mark.parametrize("size", ["0", "-1"])
    def test_a_non_positive_cache_bound_refuses_the_job(self, monkeypatch, size):
        monkeypatch.setenv("JQ_COMPILED_CACHE_BYTES", size)
        with pytest.raises(ValidationError, match="compiled_cache_bytes"):
            _compile_job("k", JqProgram("1", "", ()))


def _reading(value: object) -> FunctionText:
    """A function that gives the ``value`` it carries."""
    return FunctionText("held", 0, "def held: $held_value;", "a text", values={"held_value": value})


class TestTheValuesOfAFunction:
    """A program that composes a function is bound the function's values, as jq binds a named argument."""

    def test_the_compile_binds_them_and_an_evaluation_reads_them(self, bound):
        program = JqProgram("held.a + .n + $by", "", ("by",), (_reading({"a": 1}),))
        text = _text({"n": 10}, {"by": 100})
        assert _evaluate("k", program, text) == [111]
        assert _cached("k", text) == [111]
        assert bound == [{"held_value": {"a": 1}}]

    def test_a_refused_program_is_told_its_own_fault_with_them_bound(self, bound):
        with pytest.raises(JqCompileError, match=r"\$nope is not defined at <top-level>, line 1, column 8\n"):
            _compile_job("k", JqProgram("held + $nope", "", (), (_reading(1),)))
        assert bound == [{"held_value": 1}] * 2

    def test_a_program_that_reaches_no_function_with_values_is_compiled_with_no_argument(self, bound):
        assert _evaluate("k", JqProgram(".n", "", (), (_reading(1),)), _text({"n": 10})) == [10]
        assert bound == [None]

    def test_a_program_that_binds_a_variable_of_a_values_name_is_refused_before_any_compile(self, bound):
        program = JqProgram("held", "", ("held_value",), (_reading(1),))
        with pytest.raises(JqCompileError) as exc:
            _compile_job("k", program)
        assert str(exc.value) == "jq: $held_value is bound by a library function; a program cannot bind it"
        assert bound == []
        assert _evaluate("k", JqProgram("$held_value", "", ("held_value",)), _text(None, {"held_value": 2})) == [2]

    def test_a_binding_of_a_values_name_in_the_programs_text_leaves_the_function_its_value(self):
        program = JqProgram("2 as $held_value | [held, $held_value]", "", (), (_reading(1),))
        assert _evaluate("k", program, _text(None)) == [[1, 2]]

    def test_they_weigh_twelve_bytes_for_each_byte_of_their_json(self, compiles):
        value = {"b": "é", "a": [1, 2]}
        _compile_job("k", JqProgram("held", "", (), (_reading(value),)))
        weight = 4096 + 28 * len(compiles[-1].encode("utf-8")) + 12 * len('{"a":[1,2],"b":"é"}'.encode())
        assert jq_worker._compiled_cache().currsize == weight

    def test_a_program_they_put_over_the_bound_is_refused_with_the_cache_unchanged(self, monkeypatch, compiles):
        light, heavy = (JqProgram("held", "", (), (_reading("x" * size),)) for size in (1, 1000))
        bound = _weight(heavy) - 1
        _bound_cache_to(monkeypatch, bound)
        _compile_job("light", light)
        held = jq_worker._compiled_cache().currsize
        compiles.clear()
        with pytest.raises(JqCacheBoundError, match=f"takes about {bound + 1} bytes"):
            _compile_job("heavy", heavy)
        assert compiles == []
        assert jq_worker._compiled_cache().currsize == held
        assert _cached("light", _text(None)) == ["x"]


@pytest.fixture(scope="module")
def sized():
    generated = sized_library()
    return build_library(generated.files), generated


class TestALargeLibrary:
    """Programs over a library of thousands of defs: what one worker compiles and holds, by the count of compiles."""

    def test_one_worker_holds_every_program_and_compiles_each_once(self, sized, compiles):
        library, programs = sized[0], sized[1].programs
        sources = {f"k{n}": JqProgram(program.text, "", ()) for n, program in enumerate(programs)}
        for key, source in sources.items():
            _compile_job(key, source, library)
        assert len(compiles) == len(sources)
        compiles.clear()
        for key, source in sources.items():
            _compile_job(key, source, library)
        assert compiles == []


@pytest.fixture
def texts_read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every text of defs read from here on, in a worker that holds no library."""
    monkeypatch.setattr(jq_worker, "_library", None)
    read: list[str] = []
    split = prelude_defs.tokenize

    def counted(text: str):
        read.append(text)
        return split(text)

    monkeypatch.setattr(prelude_defs, "tokenize", counted)
    return read


def _functions(value: int) -> tuple[FunctionText, ...]:
    # New texts at each call, as each job brings its own.
    return tuple(FunctionText(name, 0, f"def {name}: {value};", "a template") for name in ("one", "two"))


def test_the_functions_programs_carry_are_read_once_for_all_the_jobs_that_carry_them(texts_read: list[str]) -> None:
    library = build_library({})
    library_job(library, compile_job, "k0", JqProgram("one + 0", "", (), _functions(1)))
    for n in range(1, 5):
        library_job(library.digest, compile_job, f"k{n}", JqProgram(f"one + two + {n}", "", (), _functions(1)))
    assert sorted(texts_read) == ["def one: 1;", "def two: 1;"]


def test_other_functions_and_another_library_are_read_for_themselves(texts_read: list[str]) -> None:
    library = build_library({"a.jq": "def base: 10;"})
    other = build_library({"a.jq": "def base: 20;"})
    program = JqProgram("one + base", "", (), _functions(1))
    text = _text(None)
    assert library_job(library, compile_and_evaluate_job, "a", program, text)[0] == [11]
    changed = JqProgram("one + base", "", (), _functions(2))
    assert library_job(library.digest, compile_and_evaluate_job, "b", changed, text)[0] == [12]
    assert library_job(other, compile_and_evaluate_job, "c", changed, text)[0] == [22]
    assert texts_read.count("def one: 1;") == 1


def test_functions_that_differ_in_a_value_alone_are_different_functions_to_a_worker() -> None:
    library = build_library({})
    library_job(library, compile_job, "k", JqProgram("1", "", ()))
    values = (1, True, 1.0)
    held = [
        library_job(library.digest, compile_and_evaluate_job, f"k{n}", JqProgram("held", "", (), (one,)), _text(None))
        for n, one in enumerate(map(_reading, values))
    ]
    assert [repr(run[0]) for run in held] == ["[1]", "[True]", "[1]"]
    assert len({jq_worker._with_functions(library, (_reading(value),)).digest for value in values}) == 3
