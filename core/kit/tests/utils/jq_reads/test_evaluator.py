"""The read analysis under a neutral typing: the reads of each construct, the refusals, the defs, the variables, a
modelled call, the read listener, and the typed failures and constant comparisons."""

from collections.abc import Mapping
from dataclasses import dataclass, field

import pytest

from tai42_kit.utils.data.jq_reads import (
    ConstantComparison,
    IndexFailure,
    ReadSet,
    SourceReads,
    SourceType,
    parse,
)
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.schema_fields import FieldDecl
from tai42_kit.utils.data.jq_reads.syntax import JqLiteral
from tai42_kit.utils.data.jq_reads.values import Origin

from ._panel import OBJECT, Panel, Recorder


def _read_set(text: str, prelude: str | None = None) -> ReadSet:
    return parse(text, prelude).analyse(Panel()).reads


def _reads(text: str) -> tuple[set[str], bool, set[str], bool, str | None]:
    reads = _read_set(text)
    left, right = (reads.fields.get(name, SourceReads(frozenset(), False)) for name in ("left", "right"))
    return (set(left.keys), left.whole, set(right.keys), right.whole, reads.fallback_reason)


NOTHING = (set(), False, set(), False, None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(".left.k", ({"k"}, False, set(), False, None), id="literal-key"),
        pytest.param('.left."k"', ({"k"}, False, set(), False, None), id="quoted-key"),
        pytest.param('.left["k"]', ({"k"}, False, set(), False, None), id="bracket-key"),
        pytest.param('.left.["k"]', ({"k"}, False, set(), False, None), id="dot-bracket-key"),
        pytest.param(".right.k.field", (set(), False, {"k"}, False, None), id="key-then-field"),
        pytest.param(".left[0]", (set(), True, set(), False, None), id="number-index-whole"),
        pytest.param(".left[]", (set(), True, set(), False, None), id="iterate-whole"),
        pytest.param(".left[.right.k]", (set(), True, {"k"}, False, None), id="dynamic-index-whole"),
        pytest.param(".left | keys", (set(), True, set(), False, None), id="keys-whole"),
        pytest.param("..", (set(), True, set(), True, None), id="recurse-whole"),
        pytest.param(".", (set(), True, set(), True, None), id="identity-result-whole"),
        pytest.param(".left", (set(), True, set(), False, None), id="source-result-whole"),
        pytest.param("$x.s.f, $__loc__", NOTHING, id="variables"),
        pytest.param(". as $r | $r.left.a", ({"a"}, False, set(), False, None), id="binding"),
        pytest.param(".left.a as $x | $x.b", ({"a"}, False, set(), False, None), id="binding-keyed"),
        pytest.param(".left as $o | $o.a, $o.b", ({"a", "b"}, False, set(), False, None), id="binding-source"),
        pytest.param(
            "if .left.a then .right.b elif .left.c then 1 else .left.d end",
            ({"a", "c", "d"}, False, {"b"}, False, None),
            id="if-elif-else",
        ),
        pytest.param("if .left.a then 1 end", ({"a"}, True, set(), True, None), id="if-without-else-passes-input-on"),
        pytest.param("try .left.a catch .", ({"a"}, False, set(), False, None), id="try-catch"),
        pytest.param("try .left.a", ({"a"}, False, set(), False, None), id="try-alone"),
        pytest.param("reduce .left.a[] as $x (0; . + $x)", ({"a"}, False, set(), False, None), id="reduce"),
        pytest.param("foreach .left.a[] as $x (0; . + 1; [$x, .])", ({"a"}, False, set(), False, None), id="foreach"),
        pytest.param(
            "reduce empty as $x (.left; .) | .a", ({"a"}, True, set(), False, None), id="reduce-initial-passes-on"
        ),
        pytest.param(
            ". as $d | reduce .left.a[] as $x ({}; $x.k[]? | {b: .}) | if . == null then $d.right else 1 end",
            ({"a"}, False, set(), True, None),
            id="reduce-whose-update-may-give-no-output-may-be-null",
        ),
        pytest.param(
            ". as $d | reduce .left.a[] as $x ({}; {b: $x}) | if . == null then $d.right else 1 end",
            ({"a"}, False, set(), False, None),
            id="reduce-whose-update-always-yields-is-its-state",
        ),
        pytest.param("[.left.a]? // .right", ({"a"}, False, set(), True, None), id="optional-left-side-may-be-empty"),
        pytest.param("[.left.a] // .right", ({"a"}, False, set(), False, None), id="true-left-side"),
        pytest.param('"value \\(.left.a)"', ({"a"}, False, set(), False, None), id="interpolation"),
        pytest.param('@base64 "\\(.right.k)"', (set(), False, {"k"}, False, None), id="format-string"),
        pytest.param("@json", (set(), True, set(), True, None), id="bare-format-on-root"),
        pytest.param("{left}", (set(), True, set(), False, None), id="object-shorthand-source"),
        pytest.param(".left | {a, b}", ({"a", "b"}, False, set(), False, None), id="object-shorthand-keyed"),
        pytest.param("{a: .left.x, (.right.y): 1}", ({"x"}, False, {"y"}, False, None), id="object-values-and-keys"),
        pytest.param('getpath(["left","a"])', (set(), True, set(), True, None), id="getpath-whole"),
        pytest.param(".left | to_entries", (set(), True, set(), False, None), id="to-entries-whole"),
        pytest.param("render", (set(), True, set(), True, None), id="prelude-call-on-root"),
        pytest.param(".left.a | render", ({"a"}, False, set(), False, None), id="prelude-call-on-keyed"),
        pytest.param(".left.a | length", ({"a"}, False, set(), False, None), id="builtin-on-keyed"),
        pytest.param(".left.a // .left.b", ({"a", "b"}, False, set(), False, None), id="alternative"),
        pytest.param(".left.a == 1 and .right.b > 2", ({"a"}, False, {"b"}, False, None), id="comparison-and-boolean"),
        pytest.param("[.left.a, .left.b] | length", ({"a", "b"}, False, set(), False, None), id="collect"),
        pytest.param("-.left.a", ({"a"}, False, set(), False, None), id="unary-minus"),
        pytest.param(".left.a?", ({"a"}, False, set(), False, None), id="optional"),
        pytest.param(".left | .a, .b", ({"a", "b"}, False, set(), False, None), id="pipe-into-source"),
        pytest.param("# .left.hidden\n.left.a", ({"a"}, False, set(), False, None), id="comment"),
        pytest.param("1 + 2 as $x | $x", NOTHING, id="binding-source-precedence"),
        pytest.param(".meta.p, .info.k", NOTHING, id="other-root-fields"),
        pytest.param(".5 + .left.a", ({"a"}, False, set(), False, None), id="number-after-dot"),
        pytest.param('.left["a\\"b"]', ({'a"b'}, False, set(), False, None), id="escaped-quote-key"),
        pytest.param('.left["k\\u0041"]', ({"kA"}, False, set(), False, None), id="unicode-escape-key"),
        pytest.param('.left["\\(.right.x)"]', (set(), True, {"x"}, False, None), id="interpolated-bracket-key"),
        pytest.param('.left."k\\(1)"', (set(), True, set(), False, None), id="interpolated-quoted-key"),
        pytest.param(".left.a or .left.b", ({"a", "b"}, False, set(), False, None), id="or"),
        pytest.param(".left.a * 2 / 3 % 4 - 1", ({"a"}, False, set(), False, None), id="arithmetic"),
        pytest.param(".left[:2]", (set(), True, set(), False, None), id="slice-upper"),
        pytest.param(".left[1:]", (set(), True, set(), False, None), id="slice-lower"),
        pytest.param(".left[.right.a:.right.b]", (set(), True, {"a", "b"}, False, None), id="slice-both"),
        pytest.param('."left".a', ({"a"}, False, set(), False, None), id="quoted-root-field"),
        pytest.param('.["left"]["a"]', ({"a"}, False, set(), False, None), id="bracket-root-field"),
        pytest.param("[] | length", NOTHING, id="empty-array"),
        pytest.param("{} | length", NOTHING, id="empty-object"),
        pytest.param('"x" as $k | {$k, $k: .left.a}', ({"a"}, False, set(), False, None), id="variable-keys"),
        pytest.param('{"q", "r": .left.a}', ({"a"}, False, set(), False, None), id="string-keys"),
        pytest.param('{"q\\(.right.z)"}', (set(), True, {"z"}, True, None), id="interpolated-key-shorthand"),
        pytest.param("{if: .left.a, then}", ({"a"}, False, set(), False, None), id="keyword-keys"),
        pytest.param("{a: .left | .x}", ({"x"}, False, set(), False, None), id="object-value-pipe"),
        pytest.param("foreach .left.a[] as $x (0; . + 1)", ({"a"}, False, set(), False, None), id="foreach-no-extract"),
        pytest.param("$__loc__ | .line", NOTHING, id="location"),
        pytest.param(".left.a | limit(1; .x)", ({"a"}, False, set(), False, None), id="call-two-arguments"),
        pytest.param("limit(1; .left.a)", ({"a"}, True, set(), True, None), id="call-on-root"),
        pytest.param(".left.a = 1", (set(), True, set(), True, None), id="assignment-result-is-the-root"),
        pytest.param(".left.a |= .x", ({"a"}, True, set(), True, None), id="update-assignment"),
        pytest.param(".a += .left.b", ({"b"}, True, set(), True, None), id="arithmetic-assignment"),
        pytest.param(".left.a = 1 | .left.b", ({"b"}, False, set(), False, None), id="assigned-copy-read"),
        pytest.param(
            ".left | (.a | .b) = 1 | .c", ({"a", "c"}, False, set(), False, None), id="assigned-pipe-reads-the-holder"
        ),
        pytest.param(".left | (.a, .b) = 1 | .c", ({"c"}, False, set(), False, None), id="assigned-comma"),
        pytest.param(
            ".left | (if .ok then .a else .b end) = 1 | .c",
            ({"ok", "c"}, False, set(), False, None),
            id="assigned-branches-read-the-condition",
        ),
        pytest.param(
            ".left | (.a // .b) = 1 | .c",
            ({"a", "c"}, False, set(), False, None),
            id="assigned-alternative-reads-the-tested-operand",
        ),
        pytest.param(
            ".left | .a[0] = 1 | .c", ({"a", "c"}, False, set(), False, None), id="assigned-element-reads-its-array"
        ),
        pytest.param(".left | .a? = 1 | .c", ({"c"}, False, set(), False, None), id="assigned-optional"),
        pytest.param(".left | (try .a catch .b) = 1 | .c", ({"c"}, False, set(), False, None), id="assigned-try"),
        pytest.param(
            ".left | .a.p = 1 | .c", ({"a", "c"}, False, set(), False, None), id="assigned-nested-key-reads-the-holder"
        ),
        pytest.param(".left | .a = .b | .c", ({"b", "c"}, False, set(), False, None), id="assigned-value-is-read"),
        pytest.param(
            ".left | (.a | select(. > 1)) = 0 | .c",
            ({"a", "c"}, False, set(), False, None),
            id="assigned-tested-key-is-read",
        ),
        pytest.param(
            ".left | (.a as $v | .b) = 1 | .c", ({"a", "c"}, False, set(), False, None), id="assigned-after-a-binding"
        ),
        pytest.param(
            ".left | def s(p): p = 1; s(.a) | .c",
            ({"a", "c"}, False, set(), False, None),
            id="assigned-through-a-parameter",
        ),
        pytest.param(".left | .a |= 1 | .c", ({"a", "c"}, False, set(), False, None), id="update-reads-its-path"),
        pytest.param(
            ".left | .a += 1 | .c", ({"a", "c"}, False, set(), False, None), id="arithmetic-update-reads-its-path"
        ),
        pytest.param(
            ".left | .a //= 1 | .c", ({"a", "c"}, False, set(), False, None), id="alternative-update-reads-its-path"
        ),
        pytest.param(".left | .a = 1", (set(), True, set(), False, None), id="assigned-copy-handed-on"),
        pytest.param(".left | .a = 1 | .[]", (set(), True, set(), False, None), id="assigned-copy-iterated"),
        pytest.param("{v: .right.k} | .v = .left.a", (set(), False, {"k"}, False, None), id="assign-on-object"),
        pytest.param(
            'if (.left.a | type) == "array" then 1 else .left.b end',
            ({"a", "b"}, False, set(), False, None),
            id="decided-condition-keeps-every-branch-read",
        ),
    ],
)
def test_each_construct_reads_its_source_keys(
    text: str, expected: tuple[set[str], bool, set[str], bool, str | None]
) -> None:
    assert _reads(text) == expected


# --- defs --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(".left | empty", NOTHING, id="empty"),
        pytest.param(".left | now", NOTHING, id="now"),
        pytest.param('.left | error("fixed")', NOTHING, id="error-with-a-fixed-message"),
        pytest.param(".left | error(.a)", ({"a"}, False, set(), False, None), id="error-with-a-read-message"),
        pytest.param('try (.left | error("fixed")) catch .', NOTHING, id="caught-error-with-a-fixed-message"),
        pytest.param(
            '.left | if .a then .b else error("fixed") end',
            ({"a", "b"}, False, set(), False, None),
            id="error-in-an-else",
        ),
        pytest.param('def f: error("fixed"); .left | f, f', NOTHING, id="error-in-a-replayed-def"),
        pytest.param("[.left.a[] | select(.k) // empty]", ({"a"}, False, set(), False, None), id="empty-fallback"),
    ],
)
def test_empty_now_and_an_error_with_a_message_read_nothing_of_their_input(
    text: str, expected: tuple[set[str], bool, set[str], bool, str | None]
) -> None:
    assert _reads(text) == expected


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        (".left | error", set()),
        ("(.left | error)?", set()),
        (".left | .x // error", {"x"}),
        ("try (.left | error) catch .", set()),
    ],
)
def test_a_bare_error_reads_its_input_whole(text: str, keys: set[str]) -> None:
    """A bare ``error`` raises its input."""
    assert _reads(text) == (keys, True, set(), False, None)


def test_an_uncalled_def_reads_nothing() -> None:
    assert _reads("def f: .left.a; .right.b") == (set(), False, {"b"}, False, None)


def test_a_called_def_reads_on_the_calls_input() -> None:
    assert _reads("def f: .a; .left.x | f") == ({"x"}, False, set(), False, None)


def test_a_filter_parameter_reads_where_the_body_applies_it() -> None:
    assert _reads("def pick(g): .left | g; pick(.k)") == ({"k"}, False, set(), False, None)


def test_a_filter_parameter_passed_on_under_its_own_name_reads_the_argument() -> None:
    assert _reads("def g(kept): kept; def f(kept): g(kept); f(.left.a)") == ({"a"}, False, set(), False, None)


def test_a_defs_own_name_inside_its_body_is_its_recursive_call() -> None:
    assert _reads("def f: if .k then f else .a end; .left | f") == ({"a", "k"}, False, set(), False, None)


def test_a_recursive_def_yields_what_its_calls_of_itself_yield() -> None:
    assert _reads("def f: if . then f else . end; .left.a | f") == ({"a"}, False, set(), False, None)


def _table_reaches(text: str) -> tuple[SourceReads, set[tuple[Origin, tuple[PathSegment, ...]]]]:
    listener = Recorder()
    reads = parse(text).analyse(Panel(), listener).reads
    return reads.variables["table"], {reach for reach in listener.reaches if reach[0][0] == "$table"}


def test_a_recursive_call_reads_only_what_its_body_reads() -> None:
    """A call of itself on its own input, with a computed argument, reads a captured variable by its keys only."""
    text = "def r($n): if $n > 3 then null else ($table.a.k // r($n + 1)) end; r(0)"
    assert _table_reaches(text) == (SourceReads(frozenset({"a"}), whole=False), {(("$table", "a", "k"), ())})
    assert set(parse(text).analyse(Panel()).reads.variables) == {"table"}


def test_a_recursive_call_on_another_input_reads_that_input_whole() -> None:
    """``f`` runs on ``.left.next.next…`` and yields ``$o.a.a….a``: ``.left.next`` is read whole where ``f`` takes it,
    and ``.right.a`` where the chain of ``.a`` starts growing."""
    text = ".right as $o | .left | def f: if .done then $o else (.next | f | .a) end; f | .c"
    listener = Recorder()
    fields = parse(text).analyse(Panel(), listener).reads.fields
    assert (fields["left"], fields["right"]) == (
        SourceReads(frozenset({"done", "next"}), False),
        SourceReads(frozenset({"a", "c"}), False),
    )
    assert {(("left", "next"), ()), (("right", "a"), ()), (("right", "c"), ())} <= set(listener.reaches)


def test_a_recursive_def_whose_result_grows_with_its_depth_is_bounded() -> None:
    assert _reads("def r: .a, (r | .b); .left | r") == ({"a"}, False, set(), False, None)


def test_a_recursive_call_with_another_argument_reads_its_def_for_each_argument() -> None:
    """``f("b")`` calls ``f("a")``: the body is read for both, so ``$table.x`` is the output read whole."""
    text = 'def f($k): if $k == "a" then $table.x else (f("a") | .[$k]) end; f("b")'
    assert _table_reaches(text) == (SourceReads(frozenset({"x"}), whole=False), {(("$table", "x"), ())})


def test_a_def_nested_in_a_def_reads_its_call_of_the_outer_def_as_a_recursive_call() -> None:
    assert _reads("def a: def b: if .k then a else .v end; b; .left | a") == ({"k", "v"}, False, set(), False, None)


def test_a_recursive_def_passing_its_filter_on_reads_the_filter_where_it_applies_it() -> None:
    text = "def m(g): if .done then g else (.next | m(g)) end; .left | m(.a)"
    assert _reads(text) == ({"a", "done", "next"}, False, set(), False, None)


def test_a_recursive_def_changing_its_filter_reads_what_the_filter_is_applied_to_whole() -> None:
    text = "def m(g): if .done then g else m(g | .b) end; .left | m(.a)"
    assert _reads(text)[1]


def test_a_local_def_shadows_a_builtin() -> None:
    assert _reads("def length: .left.n; length") == ({"n"}, False, set(), False, None)


def test_a_def_calls_the_def_its_name_had_where_it_was_made() -> None:
    text = "def f: .left.a; def g: f; def f: .right.b; g, f"
    assert _reads(text) == ({"a"}, False, {"b"}, False, None)


def test_a_def_of_an_inner_run_shadows_the_outer_def_of_its_name() -> None:
    text = "def f: .left.a; def g: f; (def f: .right.b; def h: f; g, h)"
    assert _reads(text) == ({"a"}, False, {"b"}, False, None)


# --- the typing ----------------------------------------------------------------------------------------------------


def test_a_variable_records_the_keys_it_reads() -> None:
    assert _read_set("$x.a.b, $y.c").variables == {
        "x": SourceReads(frozenset({"a"}), whole=False),
        "y": SourceReads(frozenset({"c"}), whole=False),
    }


@pytest.mark.parametrize("text", ["$x | keys", '"k" as $v | $x[$v]', "$x[]", "$x.a = 1", "path($x.a)", "del($x.a)"])
def test_a_variable_read_whole_is_whole(text: str) -> None:
    assert _read_set(text).variables["x"].whole


def test_a_document_source_records_its_top_level_keys() -> None:
    reads = parse(".k.x // .j | $x").analyse(Panel(document=True, closed=False, fields={})).reads
    assert reads.document == SourceReads(frozenset({"k", "j"}), whole=False)


def test_a_key_off_a_closed_input_it_does_not_declare_reads_null() -> None:
    assert parse(".absent.x").analyse(Panel()).index_failures == ()
    assert parse("(.absent | .x), .absent[0]").analyse(Panel()).index_failures == ()
    assert parse(".absent == 5").analyse(Panel()).constant_comparisons == ()


def test_a_field_that_is_no_source_is_typed_but_not_recorded() -> None:
    analysis = parse(".meta.k, .info[]").analyse(Panel())
    assert set(analysis.reads.fields) == {"left", "right"}
    assert all(not reads.keys and not reads.whole for reads in analysis.reads.fields.values())


def test_a_declared_entry_types_its_key_step() -> None:
    assert parse(".right.list.x").analyse(Panel()).index_failures == (IndexFailure(("right", "list"), "x", "array"),)


def test_a_written_key_fails_on_its_holder_as_a_read_does() -> None:
    assert parse(".right.list.x = 1").analyse(Panel()).index_failures == (
        IndexFailure(("right", "list"), "x", "array"),
    )


def test_a_written_key_is_told_to_the_listener_as_no_read() -> None:
    listener = Recorder()
    parse(".left.a.p = 1 | .left.b").analyse(Panel(), listener)
    assert listener.keys == [((), "left"), (("left",), "a"), ((), "left"), (("left",), "b")]
    assert not [origin for origin, _ in listener.reaches if origin[:3] == ("left", "a", "p")]


@pytest.mark.parametrize(
    ("text", "keys", "told", "targets"),
    [
        pytest.param("$table = 1", set(), set(), [()], id="variable"),
        pytest.param("$table.a.k = 1", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="nested-key"),
        pytest.param("$table.a = 1", {"a"}, {("a",)}, [("a",)], id="entry"),
        pytest.param("$table.a as $x | $x.k = 1", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="bound-entry"),
        pytest.param("$table as $x | $x.a = 1", {"a"}, {("a",)}, [("a",)], id="bound-variable"),
        pytest.param("($table.a | .k) = 1", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="pipe"),
        pytest.param(
            "($table.a, $table.b.k) = 1", {"a", "b"}, {("a",), ("b",), ("b", "k")}, [("a",), ("b", "k")], id="comma"
        ),
        pytest.param(
            "(if .left.c then .left.a else $table.a.k end) = 1", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="branch"
        ),
        pytest.param("(.left.a // $table.a.k) = 1", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="alternative"),
        pytest.param("(try $table.a.k catch .) = 1", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="try-body"),
        pytest.param("def s(p): p = 1; s($table.a.k)", {"a"}, {("a",), ("a", "k")}, [("a", "k")], id="parameter"),
    ],
)
def test_the_target_of_an_assignment_into_a_variable_is_told_to_the_listener(
    text: str, keys: set[str], told: set[tuple[str, ...]], targets: list[tuple[str, ...]]
) -> None:
    listener = Recorder()
    reads = parse(text).analyse(Panel(), listener).reads.variables["table"]
    assert {(*holder, key) for holder, key in listener.keys if holder[:1] == ("$table",)} == {
        ("$table", *path) for path in told
    }
    assert {(("$table", *target), ()) for target in targets} <= set(listener.reaches)
    assert reads == SourceReads(frozenset(keys), whole=True)


def test_an_assignment_run_inside_its_own_path_writes_its_keys() -> None:
    """The def's body runs again inside the path of its own assignment, in the filter the call gives it."""
    text = "def g(p): (if p then .a else .b end) = 1; .left | g(g(.c) | .d) | .e"
    assert _reads(text) == ({"c", "d", "e"}, False, set(), False, None)


def test_an_element_is_typed_by_the_typing() -> None:
    assert parse(".right.list[0][0]").analyse(Panel()).index_failures == (
        IndexFailure(("right", "list", ElementStep("0")), ElementStep("0"), "object"),
    )


def test_a_declared_field_types_its_value_and_its_comparisons() -> None:
    analysis = parse('.left.typed.count.x, (.left.typed.count == "a"), (.left.typed.label == "mid")').analyse(Panel())
    assert analysis.index_failures == (IndexFailure(("left", "typed", "count"), "x", "number"),)
    assert [(c.origin, c.kind) for c in analysis.constant_comparisons] == [
        (("left", "typed", "count"), "cross_type"),
        (("left", "typed", "label"), "enum"),
    ]
    assert analysis.constant_comparisons[0].literal == JqLiteral("string", '"a"', True, "a")
    assert analysis.constant_comparisons[1].decl == FieldDecl("string", ("low", "high"))
    assert isinstance(analysis.constant_comparisons[0], ConstantComparison)


def test_a_modelled_call_reads_the_variable_entry_it_names_and_yields_its_value() -> None:
    analysis = parse('lookup("k") | .x').analyse(Panel())
    assert analysis.reads.variables == {"table": SourceReads(frozenset({"k"}), whole=False)}
    assert analysis.index_failures == (IndexFailure(None, "x", "string"),)
    assert parse("lookup(.left.a)").analyse(Panel()).reads.variables == {"table": SourceReads(frozenset(), whole=True)}


@dataclass(frozen=True)
class _Followed(Panel):
    """The neutral consumer with ``$table`` a followed source."""

    variables: Mapping[str, SourceType] = field(default_factory=lambda: {"table": SourceType(OBJECT, followed=True)})


def test_a_followed_source_keeps_its_read_path_for_the_listener() -> None:
    followed, plain = Recorder(), Recorder()
    assert parse("$table[.left.k]").analyse(_Followed(), followed).reads.variables["table"].whole
    assert parse("$table[.left.k]").analyse(Panel(), plain).reads.variables["table"].whole
    assert [steps for origin, steps in followed.reaches if origin == ("$table",)] == [(ElementStep(),)]
    assert [steps for origin, steps in plain.reaches if origin == ("$table",)] == [(), (ElementStep(),)]


def test_the_listener_is_told_every_key_and_every_reach() -> None:
    listener = Recorder()
    parse(".left.a.b, (.right | keys)").analyse(Panel(), listener)
    assert [key for _origin, key in listener.keys] == ["left", "a", "b", "right"]
    assert (("right",), ()) in listener.reaches


def test_a_union_of_read_sets_reads_what_either_reads() -> None:
    first, second = _read_set(".left.a + $x.p"), _read_set(".left.b, .right[] , $x.q, $y")
    union = first.union(second)
    assert union.fields == {
        "left": SourceReads(frozenset({"a", "b"}), whole=False),
        "right": SourceReads(frozenset(), whole=True),
    }
    assert union.variables == {
        "x": SourceReads(frozenset({"p", "q"}), whole=False),
        "y": SourceReads(frozenset(), True),
    }
    fallen = first.union(_read_set("label $o | 1"))
    assert (fallen.variables, fallen.fallback_reason, fallen.fields["left"].whole) == ({}, "'label'", True)


def test_a_fold_whose_update_may_give_no_output_fails_no_step_on_the_null_it_may_leave() -> None:
    text = "def rows($r): $r.k; reduce .left.a[] as $r (.left.b; rows($r)) | .[]"
    assert parse(text).analyse(Panel()).index_failures == ()
