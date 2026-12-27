"""The reads of each construct by path, over two fields of the input: the subset, the defs and the variables."""

import pytest

from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads, parse

from ._paths import FIELDS, paths


def _read_set(text: str) -> ReadSet:
    return parse(text).analyse(FIELDS)


def _paths(text: str) -> set[str]:
    """The paths ``text`` reads; it must be a program the analysis bounds."""
    reads = _read_set(text)
    assert reads.fallback_reason is None
    return paths(reads)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(".left.k", {"left.k"}, id="literal-key"),
        pytest.param('.left."k"', {"left.k"}, id="quoted-key"),
        pytest.param('.left["k"]', {"left.k"}, id="bracket-key"),
        pytest.param('.left.["k"]', {"left.k"}, id="dot-bracket-key"),
        pytest.param(".right.k.field", {"right.k.field"}, id="key-then-field"),
        pytest.param(".left[0]", {"left"}, id="number-index-whole"),
        pytest.param(".left[]", {"left"}, id="iterate-whole"),
        pytest.param(".left[.right.k]", {"left", "right.k"}, id="dynamic-index-whole"),
        pytest.param(".left | keys", {"left"}, id="keys-whole"),
        pytest.param("..", {"left", "right"}, id="recurse-whole"),
        pytest.param(".", {"left", "right"}, id="identity-result-whole"),
        pytest.param(".left", {"left"}, id="source-result-whole"),
        pytest.param("$x.s.f, $__loc__", {"$__loc__", "$x.s.f"}, id="variables"),
        pytest.param(". as $r | $r.left.a", {"left.a"}, id="binding"),
        pytest.param(".left.a as $x | $x.b", {"left.a.b"}, id="binding-keyed"),
        pytest.param(".left as $o | $o.a, $o.b", {"left.a", "left.b"}, id="binding-source"),
        pytest.param(
            "if .left.a then .right.b elif .left.c then 1 else .left.d end",
            {"left.a", "left.c", "left.d", "right.b"},
            id="if-elif-else",
        ),
        pytest.param("if .left.a then 1 end", {"left", "right"}, id="if-without-else-passes-input-on"),
        pytest.param("try .left.a catch .", {"left.a"}, id="try-catch"),
        pytest.param("try .left.a", {"left.a"}, id="try-alone"),
        pytest.param("reduce .left.a[] as $x (0; . + $x)", {"left.a"}, id="reduce"),
        pytest.param("foreach .left.a[] as $x (0; . + 1; [$x, .])", {"left.a"}, id="foreach"),
        pytest.param("reduce empty as $x (.left; .) | .a", {"left"}, id="reduce-initial-passes-on"),
        pytest.param(
            ". as $d | reduce .left.a[] as $x ({}; $x.k[]? | {b: .}) | if . == null then $d.right else 1 end",
            {"left.a", "right"},
            id="reduce-whose-update-may-give-no-output-may-be-null",
        ),
        pytest.param(
            ". as $d | reduce .left.a[] as $x ({}; {b: $x}) | if . == null then $d.right else 1 end",
            {"left.a"},
            id="reduce-whose-update-always-yields-is-its-state",
        ),
        pytest.param("[.left.a]? // .right", {"left.a", "right"}, id="optional-left-side-may-be-empty"),
        pytest.param("[.left.a] // .right", {"left.a"}, id="true-left-side"),
        pytest.param('"value \\(.left.a)"', {"left.a"}, id="interpolation"),
        pytest.param('@base64 "\\(.right.k)"', {"right.k"}, id="format-string"),
        pytest.param("@json", {"left", "right"}, id="bare-format-on-root"),
        pytest.param("{left}", {"left"}, id="object-shorthand-source"),
        pytest.param(".left | {a, b}", {"left.a", "left.b"}, id="object-shorthand-keyed"),
        pytest.param("{a: .left.x, (.right.y): 1}", {"left.x", "right.y"}, id="object-values-and-keys"),
        pytest.param('getpath(["left","a"])', {"left", "right"}, id="getpath-whole"),
        pytest.param(".left | to_entries", {"left"}, id="to-entries-whole"),
        pytest.param("render", {"left", "right"}, id="prelude-call-on-root"),
        pytest.param(".left.a | render", {"left.a"}, id="prelude-call-on-keyed"),
        pytest.param(".left.a | length", {"left.a"}, id="builtin-on-keyed"),
        pytest.param(".left.a // .left.b", {"left.a", "left.b"}, id="alternative"),
        pytest.param(".left.a == 1 and .right.b > 2", {"left.a", "right.b"}, id="comparison-and-boolean"),
        pytest.param("[.left.a, .left.b] | length", {"left.a", "left.b"}, id="collect"),
        pytest.param("-.left.a", {"left.a"}, id="unary-minus"),
        pytest.param(".left.a?", {"left.a"}, id="optional"),
        pytest.param(".left | .a, .b", {"left.a", "left.b"}, id="pipe-into-source"),
        pytest.param("# .left.hidden\n.left.a", {"left.a"}, id="comment"),
        pytest.param("1 + 2 as $x | $x", set(), id="binding-source-precedence"),
        pytest.param(".meta.p, .info.k", set(), id="other-root-fields"),
        pytest.param(".5 + .left.a", {"left.a"}, id="number-after-dot"),
        pytest.param('.left["a\\"b"]', {'left.a"b'}, id="escaped-quote-key"),
        pytest.param('.left["k\\u0041"]', {"left.kA"}, id="unicode-escape-key"),
        pytest.param('.left["\\(.right.x)"]', {"left", "right.x"}, id="interpolated-bracket-key"),
        pytest.param('.left."k\\(1)"', {"left"}, id="interpolated-quoted-key"),
        pytest.param(".left.a or .left.b", {"left.a", "left.b"}, id="or"),
        pytest.param(".left.a * 2 / 3 % 4 - 1", {"left.a"}, id="arithmetic"),
        pytest.param(".left[:2]", {"left"}, id="slice-upper"),
        pytest.param(".left[1:]", {"left"}, id="slice-lower"),
        pytest.param(".left[.right.a:.right.b]", {"left", "right.a", "right.b"}, id="slice-both"),
        pytest.param('."left".a', {"left.a"}, id="quoted-root-field"),
        pytest.param('.["left"]["a"]', {"left.a"}, id="bracket-root-field"),
        pytest.param("[] | length", set(), id="empty-array"),
        pytest.param("{} | length", set(), id="empty-object"),
        pytest.param('"x" as $k | {$k, $k: .left.a}', {"left.a"}, id="variable-keys"),
        pytest.param('{"q", "r": .left.a}', {"left.a"}, id="string-keys"),
        pytest.param('{"q\\(.right.z)"}', {"left", "right"}, id="interpolated-key-shorthand"),
        pytest.param("{if: .left.a, then}", {"left.a"}, id="keyword-keys"),
        pytest.param("{a: .left | .x}", {"left.x"}, id="object-value-pipe"),
        pytest.param("foreach .left.a[] as $x (0; . + 1)", {"left.a"}, id="foreach-no-extract"),
        pytest.param("$__loc__ | .line", {"$__loc__.line"}, id="location"),
        pytest.param(".left.a | limit(1; .x)", {"left.a"}, id="call-two-arguments"),
        pytest.param("limit(1; .left.a)", {"left", "right"}, id="call-on-root"),
        pytest.param(".left.a = 1", {"left", "right"}, id="assignment-result-is-the-root"),
        pytest.param(".left.a |= .x", {"left", "right"}, id="update-assignment"),
        pytest.param(".a += .left.b", {"left", "right"}, id="arithmetic-assignment"),
        pytest.param(".left.a = 1 | .left.b", {"left.b"}, id="assigned-copy-read"),
        pytest.param(".left | (.a | .b) = 1 | .c", {"left.a?", "left.c"}, id="assigned-pipe-reads-the-holder"),
        pytest.param(".left | (.a, .b) = 1 | .c", {"left.c"}, id="assigned-comma"),
        pytest.param(
            ".left | (if .ok then .a else .b end) = 1 | .c",
            {"left.c", "left.ok"},
            id="assigned-branches-read-the-condition",
        ),
        pytest.param(
            ".left | (.a // .b) = 1 | .c",
            {"left.a?", "left.c"},
            id="assigned-alternative-reads-the-tested-operand",
        ),
        pytest.param(".left | .a[0] = 1 | .c", {"left.a", "left.c"}, id="assigned-element-reads-its-array"),
        pytest.param(".left | .a? = 1 | .c", {"left.c"}, id="assigned-optional"),
        pytest.param(".left | (try .a catch .b) = 1 | .c", {"left.c"}, id="assigned-try"),
        pytest.param(".left | .a.p = 1 | .c", {"left.a?", "left.c"}, id="assigned-nested-key-reads-the-holder"),
        pytest.param(".left | .a = .b | .c", {"left.b", "left.c"}, id="assigned-value-is-read"),
        pytest.param(
            ".left | (.a | select(. > 1)) = 0 | .c",
            {"left.a", "left.c"},
            id="assigned-tested-key-is-read",
        ),
        pytest.param(".left | (.a as $v | .b) = 1 | .c", {"left.a?", "left.c"}, id="assigned-after-a-binding"),
        pytest.param(
            ".left | def s(p): p = 1; s(.a) | .c",
            {"left.a?", "left.c"},
            id="assigned-through-a-parameter",
        ),
        pytest.param(".left | .a |= 1 | .c", {"left.a", "left.c"}, id="update-reads-its-path"),
        pytest.param(".left | .a += 1 | .c", {"left.a", "left.c"}, id="arithmetic-update-reads-its-path"),
        pytest.param(".left | .a //= 1 | .c", {"left.a", "left.c"}, id="alternative-update-reads-its-path"),
        pytest.param(".left | .a = 1", {"left"}, id="assigned-copy-handed-on"),
        pytest.param(".left | .a = 1 | .[]", {"left"}, id="assigned-copy-iterated"),
        pytest.param("{v: .right.k} | .v = .left.a", {"right.k"}, id="assign-on-object"),
        pytest.param(
            'if (.left.a | type) == "array" then 1 else .left.b end',
            {"left.a", "left.b"},
            id="decided-condition-keeps-every-branch-read",
        ),
    ],
)
def test_each_construct_reads_its_paths(text: str, expected: set[str]) -> None:
    assert _paths(text) == expected


# --- defs --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(".left | empty", set(), id="empty"),
        pytest.param(".left | now", set(), id="now"),
        pytest.param('.left | error("fixed")', set(), id="error-with-a-fixed-message"),
        pytest.param(".left | error(.a)", {"left.a"}, id="error-with-a-read-message"),
        pytest.param('try (.left | error("fixed")) catch .', set(), id="caught-error-with-a-fixed-message"),
        pytest.param(
            '.left | if .a then .b else error("fixed") end',
            {"left.a", "left.b"},
            id="error-in-an-else",
        ),
        pytest.param('def f: error("fixed"); .left | f, f', set(), id="error-in-a-replayed-def"),
        pytest.param("[.left.a[] | select(.k) // empty]", {"left.a"}, id="empty-fallback"),
    ],
)
def test_empty_now_and_an_error_with_a_message_read_nothing_of_their_input(text: str, expected: set[str]) -> None:
    assert _paths(text) == expected


@pytest.mark.parametrize(
    "text", [".left | error", "(.left | error)?", ".left | .x // error", "try (.left | error) catch ."]
)
def test_a_bare_error_reads_its_input_whole(text: str) -> None:
    """A bare ``error`` raises its input."""
    assert _paths(text) == {"left"}


def test_an_uncalled_def_reads_nothing() -> None:
    assert _paths("def f: .left.a; .right.b") == {"right.b"}


def test_a_called_def_reads_on_the_calls_input() -> None:
    assert _paths("def f: .a; .left.x | f") == {"left.x.a"}


def test_a_filter_parameter_reads_where_the_body_applies_it() -> None:
    assert _paths("def pick(g): .left | g; pick(.k)") == {"left.k"}


def test_a_filter_parameter_passed_on_under_its_own_name_reads_the_argument() -> None:
    assert _paths("def g(kept): kept; def f(kept): g(kept); f(.left.a)") == {"left.a"}


def test_a_defs_own_name_inside_its_body_is_its_recursive_call() -> None:
    assert _paths("def f: if .k then f else .a end; .left | f") == {"left.a", "left.k"}


def test_a_recursive_def_yields_what_its_calls_of_itself_yield() -> None:
    assert _paths("def f: if . then f else . end; .left.a | f") == {"left.a"}


def test_a_recursive_call_reads_only_what_its_body_reads() -> None:
    """A call of itself on its own input, with a computed argument, reads a captured variable by its path only."""
    assert _paths("def r($n): if $n > 3 then null else ($table.a.k // r($n + 1)) end; r(0)") == {"$table.a.k"}


def test_a_recursive_call_on_another_input_reads_that_input_whole() -> None:
    """``f`` runs on ``.left.next.next…`` and yields ``$o.a.a….a``: ``.left.next`` is read whole where ``f`` takes it,
    and ``.right.a`` where the chain of ``.a`` starts growing."""
    text = ".right as $o | .left | def f: if .done then $o else (.next | f | .a) end; f | .c"
    assert _paths(text) == {"left.done", "left.next", "right.a", "right.c"}


def test_a_recursive_def_whose_result_grows_with_its_depth_is_bounded() -> None:
    assert _paths("def r: .a, (r | .b); .left | r") == {"left.a"}


def test_a_recursive_call_with_another_argument_reads_its_def_for_each_argument() -> None:
    """``f("b")`` calls ``f("a")``: the body is read for both, so ``$table.x`` is the output read whole."""
    assert _paths('def f($k): if $k == "a" then $table.x else (f("a") | .[$k]) end; f("b")') == {"$table.x"}


def test_a_def_nested_in_a_def_reads_its_call_of_the_outer_def_as_a_recursive_call() -> None:
    assert _paths("def a: def b: if .k then a else .v end; b; .left | a") == {"left.k", "left.v"}


def test_a_recursive_def_passing_its_filter_on_reads_the_filter_where_it_applies_it() -> None:
    text = "def m(g): if .done then g else (.next | m(g)) end; .left | m(.a)"
    assert _paths(text) == {"left.a", "left.done", "left.next"}


def test_a_recursive_def_changing_its_filter_reads_what_the_filter_is_applied_to_whole() -> None:
    text = "def m(g): if .done then g else m(g | .b) end; .left | m(.a)"
    assert "left" in _paths(text)


def test_a_local_def_shadows_a_builtin() -> None:
    assert _paths("def length: .left.n; length") == {"left.n"}


def test_a_def_calls_the_def_its_name_had_where_it_was_made() -> None:
    text = "def f: .left.a; def g: f; def f: .right.b; g, f"
    assert _paths(text) == {"left.a", "right.b"}


def test_a_def_of_an_inner_run_shadows_the_outer_def_of_its_name() -> None:
    text = "def f: .left.a; def g: f; (def f: .right.b; def h: f; g, h)"
    assert _paths(text) == {"left.a", "right.b"}


# --- the sources --------------------------------------------------------------------------------------------------


def test_a_variable_records_the_paths_it_reads() -> None:
    whole = SourceReads(frozenset(), whole=True)
    assert _read_set("$x.a.b, $y.c").variables == {
        "x": SourceReads.of({"a": SourceReads.of({"b": whole})}),
        "y": SourceReads.of({"c": whole}),
    }


@pytest.mark.parametrize("text", ["$x | keys", '"k" as $v | $x[$v]', "$x[]", "$x.a = 1", "path($x.a)", "del($x.a)"])
def test_a_variable_read_whole_is_whole(text: str) -> None:
    assert _read_set(text).variables["x"].whole


def test_the_input_is_one_source_when_no_fields_are_named() -> None:
    reads = parse(".k.x // .j | $x").analyse()
    assert paths(reads) == {".k.x?", ".j?", "$x"}
    assert reads.fields == {}


def test_a_field_that_is_no_source_is_not_recorded() -> None:
    reads = _read_set(".meta.k, .info[]")
    assert (set(reads.fields), paths(reads)) == (set(FIELDS), set())


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("[.left.a.p, .left.a]", {"left.a"}, id="the-longer-first"),
        pytest.param("[.left.a, .left.a.p]", {"left.a"}, id="the-shorter-first"),
        pytest.param(".left.a.p[].q", {"left.a.p"}, id="an-element-reads-its-array"),
        pytest.param(".left.a[.right.k.j]", {"left.a", "right.k.j"}, id="a-computed-key-reads-its-object"),
        pytest.param(".left.a | keys", {"left.a"}, id="a-builtin-reads-its-input"),
        pytest.param(".left.a.p as $x | .left.b.q", {"left.a.p?", "left.b.q"}, id="a-value-never-used"),
    ],
)
def test_a_value_read_beyond_literal_keys_is_whole_at_its_own_path(text: str, expected: set[str]) -> None:
    assert _paths(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("$table = 1", id="variable"),
        pytest.param("$table.a.k = 1", id="nested-key"),
        pytest.param("$table.a as $x | $x.k = 1", id="bound-entry"),
        pytest.param("$table as $x | $x.a = 1", id="bound-variable"),
        pytest.param("($table.a | .k) = 1", id="pipe"),
        pytest.param("($table.a, $table.b.k) = 1", id="comma"),
        pytest.param("(if .left.c then .left.a else $table.a.k end) = 1", id="branch"),
        pytest.param("(.left.a // $table.a.k) = 1", id="alternative"),
        pytest.param("(try $table.a.k catch .) = 1", id="try-body"),
        pytest.param("def s(p): p = 1; s($table.a.k)", id="parameter"),
    ],
)
def test_the_variable_an_assignment_targets_is_read_whole(text: str) -> None:
    assert _read_set(text).variables["table"].whole


def test_an_assignment_run_inside_its_own_path_writes_its_keys() -> None:
    """The def's body runs again inside the path of its own assignment, in the filter the call gives it."""
    text = "def g(p): (if p then .a else .b end) = 1; .left | g(g(.c) | .d) | .e"
    assert _paths(text) == {"left.c", "left.d", "left.e"}


def test_a_union_of_read_sets_reads_what_either_reads() -> None:
    first, second = (
        _read_set(".left.a.p + $x.p + .left.c"),
        _read_set(".left.a.q, .left.b, .left.c.k, .right[], $x.q, $y"),
    )
    union = first.union(second)
    assert paths(union) == {"left.a.p", "left.a.q", "left.b", "left.c", "right", "$x.p", "$x.q", "$y"}
    fallen = first.union(_read_set("label $o | 1"))
    assert (fallen.variables, fallen.fallback_reason, fallen.fields["left"].whole) == ({}, "'label'", True)
