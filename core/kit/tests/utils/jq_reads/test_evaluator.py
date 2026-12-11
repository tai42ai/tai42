"""The read analysis under a neutral typing: the reads of each construct, the refusals, the defs, the variables, a
modelled call, the read listener, and the typed failures and constant comparisons."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import pytest

from tai42_kit.utils.data.jq_reads import (
    ConstantComparison,
    FunctionModel,
    IndexFailure,
    ReadListener,
    ReadSet,
    SourceReads,
    SourceType,
    parse,
)
from tai42_kit.utils.data.jq_reads.paths import ElementStep, PathSegment
from tai42_kit.utils.data.jq_reads.schema_fields import DECLARED_TYPE_CATEGORY, FieldDecl, object_schema_facts
from tai42_kit.utils.data.jq_reads.syntax import JqLiteral
from tai42_kit.utils.data.jq_reads.values import ANY, Alt, Origin, Value

_OBJECT = frozenset({"object"})
_ARRAY = frozenset({"array"})
_SCHEMA = object_schema_facts(
    {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "label": {"type": "string", "enum": ["low", "high"]},
            "items": {"type": "array"},
        },
    }
)


def _lookup_result(args: Sequence[PathSegment]) -> Value:
    return frozenset({Alt("string", None)})


def _lookup_reads(args: Sequence[PathSegment]) -> Mapping[str, PathSegment]:
    (key,) = args
    return {"table": key}


@dataclass(frozen=True)
class _Panel:
    """A neutral consumer: ``.left`` and ``.right`` are its sources, ``.meta`` and ``.info`` typed fields it does not
    hand, ``.left.typed`` an object of declared fields, ``.right.list`` an array; ``lookup/1`` reads ``$table``."""

    document: bool = False
    closed: bool = True
    fields: Mapping[str, SourceType] = field(
        default_factory=lambda: {
            "left": SourceType(_OBJECT),
            "right": SourceType(_OBJECT, entries={"list": _ARRAY}),
            "meta": SourceType(_OBJECT, source=False),
            "info": SourceType(_OBJECT, source=False),
        }
    )
    variables: Mapping[str, SourceType] = field(default_factory=lambda: {"table": SourceType(_OBJECT)})

    def field(self, origin: Origin) -> frozenset[str]:
        if origin == ("left", "typed"):
            return _OBJECT
        declared = self.declaration(origin)
        return ANY if declared is None else frozenset({DECLARED_TYPE_CATEGORY[declared.type]})

    def element(self, origin: Origin) -> frozenset[str]:
        return _OBJECT if origin == ("right", "list") else ANY

    def declaration(self, origin: Origin) -> FieldDecl | None:
        if origin[:2] == ("left", "typed") and len(origin) == 3 and isinstance(origin[2], str):
            return _SCHEMA.fields.get(origin[2])
        return None

    def function(self, name: str, arity: int) -> FunctionModel | None:
        return FunctionModel(_lookup_result, _lookup_reads) if (name, arity) == ("lookup", 1) else None


class _Recorder(ReadListener):
    def __init__(self) -> None:
        self.keys: list[tuple[Origin, str]] = []
        self.reaches: list[tuple[Origin, tuple[PathSegment, ...]]] = []

    def key(self, origin: Origin, key: str) -> None:
        self.keys.append((origin, key))

    def reach(self, origin: Origin, steps: tuple[PathSegment, ...]) -> None:
        self.reaches.append((origin, steps))


def _read_set(text: str, prelude: str | None = None) -> ReadSet:
    return parse(text, prelude).analyse(_Panel()).reads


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
            "reduce empty as $x (.left; .) | .a", ({"a"}, True, set(), True, None), id="reduce-initial-passes-on"
        ),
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
        pytest.param(".left.a = 1", ({"a"}, True, set(), True, None), id="assignment-result-is-the-root"),
        pytest.param(".left.a |= .x", ({"a"}, True, set(), True, None), id="update-assignment"),
        pytest.param(".a += .left.b", ({"b"}, True, set(), True, None), id="arithmetic-assignment"),
        pytest.param(".left.a = 1 | .left.b", ({"a", "b"}, False, set(), False, None), id="assigned-copy-read"),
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


def test_an_uncalled_def_reads_nothing() -> None:
    assert _reads("def f: .left.a; .right.b") == (set(), False, {"b"}, False, None)


def test_a_called_def_reads_on_the_calls_input() -> None:
    assert _reads("def f: .a; .left.x | f") == ({"x"}, False, set(), False, None)


def test_a_filter_parameter_reads_where_the_body_applies_it() -> None:
    assert _reads("def pick(g): .left | g; pick(.k)") == ({"k"}, False, set(), False, None)


def test_a_recursive_def_consumes_its_input_whole() -> None:
    assert _reads("def f: if . then f else . end; .left.a | f") == ({"a"}, False, set(), False, None)


def test_a_recursive_call_consumes_what_its_def_captured_whole() -> None:
    assert _read_set(".left as $o | def f: if .done then $o else (.next | f | .a) end; f | .c").fields["left"].whole


def test_a_local_def_shadows_a_builtin() -> None:
    assert _reads("def length: .left.n; length") == ({"n"}, False, set(), False, None)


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
    reads = parse(".k.x // .j | $x").analyse(_Panel(document=True, closed=False, fields={})).reads
    assert reads.document == SourceReads(frozenset({"k", "j"}), whole=False)


def test_a_key_off_a_closed_input_it_does_not_declare_reads_null() -> None:
    assert parse(".absent.x").analyse(_Panel()).index_failures == ()
    assert parse("(.absent | .x), .absent[0]").analyse(_Panel()).index_failures == ()
    assert parse(".absent == 5").analyse(_Panel()).constant_comparisons == ()


def test_a_field_that_is_no_source_is_typed_but_not_recorded() -> None:
    analysis = parse(".meta.k, .info[]").analyse(_Panel())
    assert set(analysis.reads.fields) == {"left", "right"}
    assert all(not reads.keys and not reads.whole for reads in analysis.reads.fields.values())


def test_a_declared_entry_types_its_key_step() -> None:
    assert parse(".right.list.x").analyse(_Panel()).index_failures == (IndexFailure(("right", "list"), "x", "array"),)


def test_an_element_is_typed_by_the_typing() -> None:
    assert parse(".right.list[0][0]").analyse(_Panel()).index_failures == (
        IndexFailure(("right", "list", ElementStep("0")), ElementStep("0"), "object"),
    )


def test_a_declared_field_types_its_value_and_its_comparisons() -> None:
    analysis = parse('.left.typed.count.x, (.left.typed.count == "a"), (.left.typed.label == "mid")').analyse(_Panel())
    assert analysis.index_failures == (IndexFailure(("left", "typed", "count"), "x", "number"),)
    assert [(c.origin, c.kind) for c in analysis.constant_comparisons] == [
        (("left", "typed", "count"), "cross_type"),
        (("left", "typed", "label"), "enum"),
    ]
    assert analysis.constant_comparisons[0].literal == JqLiteral("string", '"a"', True, "a")
    assert analysis.constant_comparisons[1].decl == FieldDecl("string", ("low", "high"))
    assert isinstance(analysis.constant_comparisons[0], ConstantComparison)


def test_a_modelled_call_reads_the_variable_entry_it_names_and_yields_its_value() -> None:
    analysis = parse('lookup("k") | .x').analyse(_Panel())
    assert analysis.reads.variables == {"table": SourceReads(frozenset({"k"}), whole=False)}
    assert analysis.index_failures == (IndexFailure(None, "x", "string"),)
    assert parse("lookup(.left.a)").analyse(_Panel()).reads.variables == {"table": SourceReads(frozenset(), whole=True)}


@dataclass(frozen=True)
class _Followed(_Panel):
    """The neutral consumer with ``$table`` a followed source."""

    variables: Mapping[str, SourceType] = field(default_factory=lambda: {"table": SourceType(_OBJECT, followed=True)})


def test_a_followed_source_keeps_its_read_path_for_the_listener() -> None:
    followed, plain = _Recorder(), _Recorder()
    assert parse("$table[.left.k]").analyse(_Followed(), followed).reads.variables["table"].whole
    assert parse("$table[.left.k]").analyse(_Panel(), plain).reads.variables["table"].whole
    assert [steps for origin, steps in followed.reaches if origin == ("$table",)] == [(ElementStep(),)]
    assert [steps for origin, steps in plain.reaches if origin == ("$table",)] == [(), (ElementStep(),)]


def test_the_listener_is_told_every_key_and_every_reach() -> None:
    listener = _Recorder()
    parse(".left.a.b, (.right | keys)").analyse(_Panel(), listener)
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
