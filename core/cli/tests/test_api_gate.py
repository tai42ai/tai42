"""Unit tests for the release API-diff gate (griffe rides the ``api-gate`` extra). Hermetic:
the pure decision helpers are tested directly, the git-backed helpers and the full griffe
end-to-end run against a throwaway repo built under ``tmp_path``. No network and no real
PyPI or tag are touched."""

from __future__ import annotations

import subprocess
from pathlib import Path

import griffe
import pytest

from tai42_cli import api_gate, api_gate_values

from .ascii_locale import run_python_under_ascii_locale

# ----------------------------------------------------------------- version parse


@pytest.mark.parametrize(
    ("version", "expected"),
    [("1.8.0", (1, 8, 0)), ("0.3.1", (0, 3, 1)), ("2.0.0", (2, 0, 0))],
)
def test_parse_version(version: str, expected: tuple[int, int, int]):
    assert api_gate._parse_version(version) == expected


def test_parse_version_rejects_non_semver():
    with pytest.raises(SystemExit):
        api_gate._parse_version("1.2")


# --------------------------------------------------------------------- bump class


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("1.0.0", "2.0.0", "major"),
        ("1.0.0", "1.1.0", "minor"),
        ("1.0.0", "1.0.1", "patch"),
        ("0.1.0", "0.2.0", "minor"),
        ("0.1.0", "1.0.0", "major"),
    ],
)
def test_bump_class(old: str, new: str, expected: str):
    assert api_gate._bump_class(old, new) == expected


@pytest.mark.parametrize(("old", "new"), [("1.1.0", "1.0.0"), ("1.0.0", "1.0.0")])
def test_bump_class_non_increasing_fails_loudly(old: str, new: str):
    with pytest.raises(SystemExit):
        api_gate._bump_class(old, new)


# ------------------------------------------------------------------- allowed set


@pytest.mark.parametrize(
    ("mode", "new_major", "expected"),
    [
        # label-honesty is version-aware: a >=1.0 package may break only in a
        # major, a 0.x one may break in a minor (or major).
        ("label-honesty", 1, {"major"}),
        ("label-honesty", 2, {"major"}),
        ("label-honesty", 0, {"minor", "major"}),
        # strict is major-only for every version.
        ("strict", 0, {"major"}),
        ("strict", 1, {"major"}),
    ],
)
def test_allowed_bumps(mode: str, new_major: int, expected: set[str]):
    assert api_gate._allowed_bumps(mode, new_major) == frozenset(expected)


def test_allowed_bumps_unknown_mode_fails_loudly():
    with pytest.raises(SystemExit):
        api_gate._allowed_bumps("bogus", 1)


def test_version_class():
    assert api_gate._version_class(0) == "0.x"
    assert api_gate._version_class(1) == ">=1.0"
    assert api_gate._version_class(2) == ">=1.0"


# ----------------------------------------------------------- decision matrix glue
# The exact pass/fail table the gate exists to enforce, exercised through the
# real decision helper (no git, no griffe).


@pytest.mark.parametrize(
    ("mode", "old", "new", "has_breaking", "passes"),
    [
        # A >=1.0 package sneaking a breaking change into a minor is the incident
        # the gate must catch.
        ("label-honesty", "1.0.0", "1.1.0", True, False),
        # A 0.x package's breaking change is honest as a minor.
        ("label-honesty", "0.1.0", "0.2.0", True, True),
        # A >=1.0 package's breaking change is honest as a major.
        ("label-honesty", "1.0.0", "2.0.0", True, True),
        # strict never lets a 0.x break outside a major.
        ("strict", "0.1.0", "0.2.0", True, False),
        # strict lets a major carry it.
        ("strict", "1.0.0", "2.0.0", True, True),
        # No breaking surface change always passes, whatever the bump.
        ("label-honesty", "1.0.0", "1.0.1", False, True),
        ("strict", "0.1.0", "0.1.1", False, True),
    ],
)
def test_gate_decision_matrix(mode: str, old: str, new: str, has_breaking: bool, passes: bool):
    result, reason = api_gate._gate_passes(mode, old, new, has_breaking)
    assert result is passes
    if has_breaking and not passes:
        # A failure names mode, version class, computed class and bump.
        assert f"mode={mode}" in reason
        assert "version class=" in reason
        assert "computed allowed bump(s)=" in reason
        assert "bump=" in reason


def test_allowed_set_renders_comma_joined_sorted_no_brackets():
    # A 0.x package breaking in a patch: allowed={minor,major}, so the multi-element
    # rendering is exercised — pinned to the exact "major,minor" form (parity with
    # the mjs gate), never a bracketed/quoted list.
    _, reason = api_gate._gate_passes("label-honesty", "0.1.0", "0.1.1", True)
    assert "computed allowed bump(s)=major,minor, bump=patch" in reason
    assert "[" not in reason
    assert "'" not in reason


# ------------------------------------------------------ doc-only call filter
# A doc-only change to a known decorator/constructor call (``Field``, ``Typer``,
# ``Option``/``Argument``) confined to that callee's documentation keywords is
# metadata, not API surface — the gate reports the changed value, the filter
# drops it. Every non-doc change stays breaking, and any unknown callee or
# unparseable expression keeps the value change breaking (breaking-by-default).


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # The real skeleton-2.1.0 incident: only the Field description changed.
        (
            "Field(default=None, gt=0, description='...old...')",
            "Field(default=None, gt=0, description='...new...')",
        ),
        # Title-only and examples-only edits are equally documentation.
        ("Field(default=1, title='A')", "Field(default=1, title='B')"),
        ("Field(default=1, examples=[1])", "Field(default=1, examples=[2])"),
        # A dotted ``pydantic.Field`` callee is recognised too.
        (
            "pydantic.Field(default=1, description='a')",
            "pydantic.Field(default=1, description='b')",
        ),
        # The tai42-cli 3.4.0 incident: only the Typer help text changed.
        (
            "typer.Typer(name='interactions', help='...old...', no_args_is_help=True)",
            "typer.Typer(name='interactions', help='...new...', no_args_is_help=True)",
        ),
        # A typer ``Option`` help-only edit is documentation.
        ("Option(None, '--flag', help='old')", "Option(None, '--flag', help='new')"),
        # Adding an x-tai42-expression annotation by wrapping a bare-literal default
        # into a Field with the SAME default is documentation metadata.
        ("None", "Field(default=None, json_schema_extra={'x-tai42-expression': 'jq:.a'})"),
        # Wrapping a non-None literal default with a doc-only json_schema_extra is too.
        ("42", "Field(default=42, json_schema_extra={'examples': [42]})"),
        # ADDING a doc-only json_schema_extra to an existing Field (absent -> present).
        (
            "Field(default=None, gt=0)",
            "Field(default=None, gt=0, json_schema_extra={'description': 'help'})",
        ),
        # EDITING an x-tai42-expression payload in place is documentation.
        (
            "Field(default=1, json_schema_extra={'x-tai42-expression': 'a'})",
            "Field(default=1, json_schema_extra={'x-tai42-expression': 'b'})",
        ),
        # The same key written as the constant that names it.
        (
            "Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: expression_annotation(label='a')})",
            "Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: expression_annotation(label='b')})",
        ),
        (
            "Field(json_schema_extra={'x-tai42-expression': 'a'})",
            "Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: 'b'})",
        ),
        # A type alias whose Field annotates it changes in the Field's documentation alone.
        (
            "Annotated[T | None, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: 'a'})]",
            "Annotated[T | None, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: 'b'})]",
        ),
        # EDITING a description key inside json_schema_extra in place is documentation.
        (
            "Field(default=1, json_schema_extra={'description': 'a'})",
            "Field(default=1, json_schema_extra={'description': 'b'})",
        ),
        # Adding a doc-only key alongside a preserved one is a doc-only delta.
        (
            "Field(default=1, json_schema_extra={'title': 't'})",
            "Field(default=1, json_schema_extra={'title': 't', 'examples': [1]})",
        ),
        # A literal wrapped into a Field that adds a doc-only json_schema_extra AND a
        # documentation keyword.
        (
            "None",
            "Field(default=None, description='d', json_schema_extra={'title': 't'})",
        ),
    ],
)
def test_doc_only_call_change_is_not_breaking(old: str, new: str):
    assert api_gate_values._is_doc_only_call_change(old, new) is True


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A default value change is real surface, never forgiven.
        ("Field(default=None, gt=0)", "Field(default=5, gt=0)"),
        # A constraint (gt) change is real surface.
        ("Field(default=None, gt=0)", "Field(default=None, gt=1)"),
        # Unknown-callee attribute value changes stay breaking.
        ("some_call(a=1)", "some_call(a=2)"),
        ("42", "43"),
        # A description edit paired with a real default change is still breaking.
        (
            "Field(default=None, description='a')",
            "Field(default=5, description='b')",
        ),
        # An unparseable expression is a parse failure -> still breaking, no crash.
        ("Field(", "Field("),
        # A Typer help edit that ALSO flips a behaviour keyword is real surface.
        (
            "typer.Typer(name='interactions', help='old', no_args_is_help=True)",
            "typer.Typer(name='interactions', help='new', no_args_is_help=False)",
        ),
        # A Typer ``name`` change is real surface, not documentation.
        (
            "typer.Typer(name='old', help='same')",
            "typer.Typer(name='new', help='same')",
        ),
        # A literal wrapped into a Field whose default DIFFERS from it is real surface,
        # even when the wrap also adds json_schema_extra.
        ("None", "Field(default=5, json_schema_extra={'description': 'd'})"),
        # Adding json_schema_extra while ALSO changing a non-doc kwarg (gt) is breaking.
        (
            "Field(default=None, gt=0)",
            "Field(default=None, gt=1, json_schema_extra={'description': 'd'})",
        ),
        # Adding json_schema_extra while ALSO changing the default is breaking.
        (
            "Field(default=None)",
            "Field(default=5, json_schema_extra={'description': 'd'})",
        ),
        # Flipping a ``secret`` redaction marker in place is behaviour, not doc.
        (
            "Field(default=1, json_schema_extra={'secret': True})",
            "Field(default=1, json_schema_extra={'secret': False})",
        ),
        # Flipping a settings ``reload`` disposition in place is behaviour.
        (
            "Field(default=1, json_schema_extra={'reload': 'recycle'})",
            "Field(default=1, json_schema_extra={'reload': 'excluded'})",
        ),
        # Adding a behavioural ``secret`` marker via the wrap is breaking.
        ("None", "Field(default=None, json_schema_extra={'secret': True})"),
        # A mixed delta — a forgiven doc key AND a behavioural key together — stays breaking.
        (
            "Field(default=1, json_schema_extra={'x-tai42-expression': 'a'})",
            "Field(default=1, json_schema_extra={'x-tai42-expression': 'b', 'secret': True})",
        ),
        # Any other name in a key's place is an unknown key.
        ("Field(json_schema_extra={OTHER_KEY: 'a'})", "Field(json_schema_extra={OTHER_KEY: 'b'})"),
        # One key under both its spellings is a duplicate.
        (
            "Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: 'a'})",
            "Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: 'a', 'x-tai42-expression': 'b'})",
        ),
        # An annotated type alias: its type, its behaviour, its metadata's count and its default are surface.
        ("Annotated[int, Field(description='a')]", "Annotated[str, Field(description='b')]"),
        ("Annotated[int, Field(description='a', ge=1)]", "Annotated[int, Field(description='b', ge=2)]"),
        ("Annotated[int, Field(description='a')]", "Annotated[int, Field(description='b'), Strict()]"),
        ("Annotated[int, factory()]", "Annotated[int, Field(default=factory())]"),
        ("Other[int, Field(description='a')]", "Other[int, Field(description='b')]"),
        # A callable (non-literal) json_schema_extra is never a doc-only delta.
        (
            "Field(default=1, json_schema_extra=_secret_marker)",
            "Field(default=1, json_schema_extra=_public_marker)",
        ),
        # A ``**expansion`` inside json_schema_extra is non-literal — fails closed.
        (
            "Field(default=1, json_schema_extra={'description': 'a'})",
            "Field(default=1, json_schema_extra={**base, 'description': 'b'})",
        ),
        # REMOVING a behavioural key entirely (present -> absent) stays breaking.
        (
            "Field(default=1, json_schema_extra={'secret': True})",
            "Field(default=1)",
        ),
        # Wrapping a literal into a Field that also adds a non-doc kwarg (alias) is surface.
        ("None", "Field(default=None, alias='y', json_schema_extra={'description': 'd'})"),
        # json_schema_extra is Field-only: a Typer callee does not get the carve-out.
        (
            "typer.Typer(name='a', json_schema_extra={'description': 'd'})",
            "typer.Typer(name='a', json_schema_extra={'description': 'e'})",
        ),
    ],
)
def test_non_doc_call_change_stays_breaking(old: str, new: str):
    assert api_gate_values._is_doc_only_call_change(old, new) is False


# ----------------------------------------------------- additive collection growth


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Dict gained a key (the real KIND_MANIFEST_BINDINGS SANDBOX addition shape).
        ("{'a': 1}", "{'a': 1, 'b': 2}"),
        # MappingProxyType wraps a dict; the wrapper is peeled before comparison.
        (
            "MappingProxyType({'kind': tool})",
            "MappingProxyType({'kind': tool, 'sandbox': sbx})",
        ),
        # Set gained a member.
        ("{'a', 'b'}", "{'a', 'b', 'c'}"),
        # frozenset wraps a set (the TIER2_*_REFUSED_KEYS additions shape).
        ("frozenset({'x'})", "frozenset({'x', 'y'})"),
        # Tuple gained an element by appending (the DEFAULT_API_ROUTERS shape).
        ("(a, b)", "(a, b, c)"),
        # Tuple gained an element mid-sequence — alphabetical insert, order kept.
        ("('a', 'c')", "('a', 'b', 'c')"),
        # List gained an element mid-sequence.
        ("['a', 'c']", "['a', 'b', 'c']"),
    ],
)
def test_additive_collection_growth_is_not_breaking(old: str, new: str):
    assert api_gate_values._is_additive_collection_growth(old, new) is True


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # An element removal is a real break, never additive.
        ("{'a': 1, 'b': 2}", "{'a': 1}"),
        ("{'a', 'b'}", "{'a'}"),
        ("(a, b, c)", "(a, b)"),
        # An element edit (same length, different member) is breaking.
        ("{'a', 'b'}", "{'a', 'c'}"),
        ("(a, b)", "(a, c)"),
        # A changed value for a preserved dict key is breaking.
        ("{'a': 1, 'b': 2}", "{'a': 1, 'b': 3}"),
        # A tuple reorder disturbs pre-existing order — not a pure insertion.
        ("(a, b, c)", "(c, b, a)"),
        # A wrapper-type change (frozenset -> set) is not additive growth.
        ("frozenset({'x'})", "{'x', 'y'}"),
        # A collection collapsing to a scalar is a type change.
        ("{'a', 'b'}", "5"),
        # A duplicate dict key makes the mapping ambiguous -> fail closed.
        ("{'a': 1, 'a': 2}", "{'a': 1, 'a': 2, 'b': 3}"),
        # A non-collection expression is never additive growth.
        ("42", "43"),
        # Identical collections are not growth.
        ("{'a': 1}", "{'a': 1}"),
        ("(a, b)", "(a, b)"),
        # A parse failure fails closed to False with no crash.
        ("{'a':", "{'a': 1}"),
    ],
)
def test_non_additive_collection_change_stays_breaking(old: str, new: str):
    assert api_gate_values._is_additive_collection_growth(old, new) is False


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A member appended (the real AnswerStatus expansion shape).
        (
            "Literal['answered', 'error', 'silent']",
            "Literal['answered', 'error', 'silent', 'merged', 'superseded']",
        ),
        # A member inserted mid-sequence — the old members keep their order.
        ("Literal['a', 'c']", "Literal['a', 'b', 'c']"),
        # A single-member alias normalises to a one-tuple and grows.
        ("Literal['a']", "Literal['a', 'b']"),
        # A dotted ``typing.Literal`` reference, identical spelling on both sides.
        ("typing.Literal['a']", "typing.Literal['a', 'b']"),
        # A ``t.Literal`` alias reference, identical spelling on both sides.
        ("t.Literal['x', 'y']", "t.Literal['x', 'y', 'z']"),
    ],
)
def test_additive_literal_growth_is_not_breaking(old: str, new: str):
    assert api_gate_values._is_additive_literal_growth(old, new) is True


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A member removal is a real break, never additive.
        ("Literal['a', 'b']", "Literal['a']"),
        # A member edit (same length, different member) is breaking.
        ("Literal['a', 'b']", "Literal['a', 'c']"),
        # A reorder disturbs the pre-existing order — not a pure insertion.
        ("Literal['a', 'b', 'c']", "Literal['c', 'b', 'a']"),
        # Identical aliases are not growth.
        ("Literal['a', 'b']", "Literal['a', 'b']"),
        # A spelling change of the reference (bare -> dotted) is not pure growth.
        ("Literal['a']", "typing.Literal['a', 'b']"),
        # Literal -> non-Literal (a plain tuple) is a type change.
        ("Literal['a', 'b']", "('a', 'b', 'c')"),
        # Literal -> a different subscript reference is a type change.
        ("Literal['a']", "Foo['a', 'b']"),
        # A non-Literal subscript is never additive literal growth.
        ("Foo['a']", "Foo['a', 'b']"),
        # A dotted reference whose final name is not ``Literal`` is not a Literal alias.
        ("foo.Bar['a']", "foo.Bar['a', 'b']"),
        # A subscript whose value is neither a name nor an attribute fails closed.
        ("m[0]['a']", "m[0]['a', 'b']"),
        # Non-constant members fail closed.
        ("Literal[a, b]", "Literal[a, b, c]"),
        # A non-subscript expression is never additive literal growth.
        ("('a', 'b')", "('a', 'b', 'c')"),
        # A parse failure fails closed to False with no crash.
        ("Literal['a'", "Literal['a', 'b']"),
    ],
)
def test_non_additive_literal_change_stays_breaking(old: str, new: str):
    assert api_gate_values._is_additive_literal_growth(old, new) is False


# ------------------------------------------------------------------- config read


def test_read_mode_valid(tmp_path: Path):
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: strict\n")
    assert api_gate._read_mode(config) == "strict"


def test_read_mode_unknown_fails_loudly(tmp_path: Path):
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: whatever\n")
    with pytest.raises(SystemExit):
        api_gate._read_mode(config)


def test_read_mode_missing_file_fails_loudly(tmp_path: Path):
    with pytest.raises(SystemExit):
        api_gate._read_mode(tmp_path / "api-gate.yml")


# --------------------------------------------------------------- voided tags read


def test_read_voided_tags_absent_is_empty(tmp_path: Path):
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: label-honesty\n")
    assert api_gate._read_voided_tags(config) == {}


def test_read_voided_tags_maps_tag_to_reason(tmp_path: Path):
    config = tmp_path / "api-gate.yml"
    config.write_text(
        "mode: label-honesty\nvoided_tags:\n  - tag: widget-v2.1.0\n    reason: release job failed before publishing\n"
    )
    assert api_gate._read_voided_tags(config) == {"widget-v2.1.0": "release job failed before publishing"}


_READER_UNDER_ASCII_LOCALE = """
import sys
from pathlib import Path
from tai42_cli import api_gate
print(ascii(getattr(api_gate, sys.argv[1])(Path(sys.argv[2]))))
"""


@pytest.mark.parametrize(
    ("reader", "content", "expected"),
    [
        ("_read_mode", b"# caf\xc3\xa9\nmode: strict\n", "'strict'"),
        (
            "_read_voided_tags",
            b"mode: strict\nvoided_tags:\n  - tag: widget-v2.1.0\n    reason: caf\xc3\xa9\n",
            "{'widget-v2.1.0': 'caf\\xe9'}",
        ),
        ("_read_pyproject", b'[project]\nname = "caf\xc3\xa9"\n', "{'project': {'name': 'caf\\xe9'}}"),
    ],
)
def test_a_config_reader_decodes_utf8_whatever_the_locale(
    tmp_path: Path, reader: str, content: bytes, expected: str
) -> None:
    path = tmp_path / "config"
    path.write_bytes(content)

    exit_code, output = run_python_under_ascii_locale(_READER_UNDER_ASCII_LOCALE, reader, str(path))

    assert exit_code == 0, output
    assert output == expected + "\n"


def test_read_voided_tags_missing_file_fails_loudly(tmp_path: Path):
    with pytest.raises(SystemExit):
        api_gate._read_voided_tags(tmp_path / "api-gate.yml")


def test_read_voided_tags_malformed_entry_fails_loudly(tmp_path: Path):
    # An entry missing 'reason' is not a complete {tag, reason} mapping.
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: label-honesty\nvoided_tags:\n  - tag: widget-v2.1.0\n")
    with pytest.raises(SystemExit):
        api_gate._read_voided_tags(config)


def test_read_voided_tags_non_list_fails_loudly(tmp_path: Path):
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: label-honesty\nvoided_tags: widget-v2.1.0\n")
    with pytest.raises(SystemExit):
        api_gate._read_voided_tags(config)


# --------------------------------------------------------------- module discovery


def _make_src(src: Path) -> None:
    src.mkdir(parents=True)
    (src / "pkgmod").mkdir()
    (src / "pkgmod" / "__init__.py").write_text("x = 1\n")
    (src / "filemod.py").write_text("y = 2\n")  # single-file top module
    (src / "__init__.py").write_text("")  # excluded
    (src / "py.typed").write_text("")  # not a module
    (src / "helper.egg-info").mkdir()  # excluded
    (src / "__pycache__").mkdir()  # excluded


def test_top_modules_worktree_enumerates_dirs_and_files(tmp_path: Path):
    src = tmp_path / "src"
    _make_src(src)
    assert api_gate._top_modules_worktree(src) == {"pkgmod", "filemod"}


def test_top_modules_worktree_missing_dir_fails_loudly(tmp_path: Path):
    with pytest.raises(SystemExit):
        api_gate._top_modules_worktree(tmp_path / "nope")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "Test")


def test_top_modules_ref_symmetric_with_worktree(tmp_path: Path):
    # A single-file top module present at the ref must be enumerated by the same
    # import name the worktree side yields — otherwise it reads as a spurious
    # removal and is never diffed.
    _init_repo(tmp_path)
    src = tmp_path / "core" / "widget" / "src"
    _make_src(src)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "tag", "widget-v0.1.0")

    at_ref = api_gate._top_modules_ref("widget-v0.1.0", "core/widget/src", tmp_path)
    at_worktree = api_gate._top_modules_worktree(src)
    assert at_ref == at_worktree == {"pkgmod", "filemod"}


def test_previous_tag(tmp_path: Path):
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    for v in ("0.1.0", "0.2.0", "1.0.0"):
        _git(tmp_path, "tag", f"widget-v{v}")
    assert api_gate._previous_tag("widget", "1.1.0", tmp_path) == "widget-v1.0.0"
    assert api_gate._previous_tag("widget", "0.2.0", tmp_path) == "widget-v0.1.0"
    assert api_gate._previous_tag("widget", "0.1.0", tmp_path) is None


def test_previous_tag_skips_voided(tmp_path: Path):
    # A voided tag is skipped when picking the baseline: the next-lower real tag wins,
    # so a fix-forward above a dead tag diffs against the last published release. The
    # voided set is sourced from the gate config at the seam, not passed by the caller.
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    for v in ("2.0.6", "2.1.0"):
        _git(tmp_path, "tag", f"widget-v{v}")
    assert api_gate._previous_tag("widget", "2.1.1", tmp_path) == "widget-v2.1.0"
    config = tmp_path / "api-gate.yml"
    config.write_text(
        "mode: label-honesty\nvoided_tags:\n  - tag: widget-v2.1.0\n    reason: release job failed before publishing\n"
    )
    assert api_gate._previous_tag("widget", "2.1.1", tmp_path, config_path=config) == "widget-v2.0.6"


def test_previous_tag_reads_voids_from_default_config(tmp_path: Path):
    # With no config_path given, the default <repo_root>/.github/api-gate.yml is read,
    # so the boot-gate callers that pass only (package, version, repo_root) are covered.
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    for v in ("2.0.6", "2.1.0"):
        _git(tmp_path, "tag", f"widget-v{v}")
    gh = tmp_path / ".github"
    gh.mkdir()
    (gh / "api-gate.yml").write_text(
        "mode: label-honesty\nvoided_tags:\n  - tag: widget-v2.1.0\n    reason: release job failed before publishing\n"
    )
    assert api_gate._previous_tag("widget", "2.1.1", tmp_path) == "widget-v2.0.6"


def test_previous_tag_absent_config_means_no_voids(tmp_path: Path):
    # The boot-gate callers run against trees that carry no api-gate config; an absent
    # config means "no voids" and must never crash the lookup.
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    for v in ("2.0.6", "2.1.0"):
        _git(tmp_path, "tag", f"widget-v{v}")
    missing = tmp_path / "nope.yml"
    assert not missing.exists()
    assert api_gate._previous_tag("widget", "2.1.1", tmp_path, config_path=missing) == "widget-v2.1.0"


def test_previous_tag_malformed_config_fails_loudly(tmp_path: Path):
    # A present but malformed config still raises through the seam — a bad voided record
    # is never swallowed on the way to a baseline.
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    _git(tmp_path, "tag", "widget-v2.1.0")
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: label-honesty\nvoided_tags:\n  - tag: widget-v2.1.0\n")
    with pytest.raises(SystemExit):
        api_gate._previous_tag("widget", "2.1.1", tmp_path, config_path=config)


def test_voided_tags_existing_tag_ok(tmp_path: Path):
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    _git(tmp_path, "tag", "widget-v2.1.0")
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: label-honesty\nvoided_tags:\n  - tag: widget-v2.1.0\n    reason: dead tag\n")
    assert api_gate._voided_tags(config, tmp_path) == {"widget-v2.1.0": "dead tag"}


def test_voided_tags_missing_tag_fails_loudly(tmp_path: Path):
    # A voided entry naming a tag that does not exist in the repo is a stale/typo'd
    # record and must fail the gate loudly rather than be silently ignored.
    _init_repo(tmp_path)
    (tmp_path / "f.txt").write_text("1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")
    config = tmp_path / "api-gate.yml"
    config.write_text("mode: label-honesty\nvoided_tags:\n  - tag: widget-v9.9.9\n    reason: never existed\n")
    with pytest.raises(SystemExit):
        api_gate._voided_tags(config, tmp_path)


# ---------------------------------------------------------- griffe end-to-end run
# Full main() over a synthetic git repo, exercising the module diff + griffe
# breakage classification + the gate's attribute-value rule + decision together.


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    *,
    package: str,
    member_dir: str,
    version: str,
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        [
            "tai42-api-gate",
            "--package",
            package,
            "--dir",
            member_dir,
            "--version",
            version,
            "--repo-root",
            str(repo),
        ],
    )
    api_gate.main()


def _write_pyproject(member: Path, name: str, dependencies: tuple[str, ...] = ()) -> None:
    member.mkdir(parents=True, exist_ok=True)
    deps = ", ".join(f'"{dep}"' for dep in dependencies)
    (member / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "0"\ndependencies = [{deps}]\n')


def _build_release_repo(repo: Path, *, mode: str, old_version: str, old_body: str, new_body: str) -> None:
    (repo / ".github").mkdir(parents=True)
    (repo / ".github" / "api-gate.yml").write_text(f"mode: {mode}\n")
    _write_pyproject(repo / "core" / "widget", "widget")
    src = repo / "core" / "widget" / "src" / "widget"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text(old_body)
    _init_repo(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release")
    _git(repo, "tag", f"widget-v{old_version}")
    (src / "__init__.py").write_text(new_body)


_KEEP = "def keep(a: int) -> int:\n    return a\n"
_REMOVE = "def gone(a: int) -> int:\n    return a\n"


@pytest.mark.parametrize(
    ("mode", "old", "new", "should_fail"),
    [
        ("label-honesty", "1.0.0", "1.1.0", True),  # breaking removal in a minor
        ("label-honesty", "0.1.0", "0.2.0", False),  # honest on 0.x
        ("label-honesty", "1.0.0", "2.0.0", False),  # honest on major
        ("strict", "0.1.0", "0.2.0", True),  # strict forbids 0.x minor break
    ],
)
def test_end_to_end_breaking_removal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    old: str,
    new: str,
    should_fail: bool,
):
    _build_release_repo(
        tmp_path,
        mode=mode,
        old_version=old,
        old_body=_KEEP + _REMOVE,
        new_body=_KEEP,  # drops `gone` -> breaking
    )
    if should_fail:
        with pytest.raises(SystemExit):
            _run_main(
                monkeypatch,
                tmp_path,
                package="widget",
                member_dir="core/widget",
                version=new,
            )
    else:
        _run_main(
            monkeypatch,
            tmp_path,
            package="widget",
            member_dir="core/widget",
            version=new,
        )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("logging.getLogger(__name__)", True),
        ("getLogger('x')", True),
        ("  logging.getLogger(__name__)  ", True),
        ("Logger('x')", False),
        ("logging.getLogger", False),
        ("1", False),
        (None, False),
    ],
)
def test_is_logger_binding(value: str | None, expected: bool):
    assert api_gate_values.is_logger_binding(value) is expected


def test_end_to_end_module_logger_removal_passes_at_minor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _build_release_repo(
        tmp_path,
        mode="label-honesty",
        old_version="1.0.0",
        old_body="import logging\n\nlogger = logging.getLogger(__name__)\n\n" + _KEEP,
        new_body=_KEEP,  # the module log channel goes; the API stays
    )
    _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="1.1.0")


def test_end_to_end_additive_change_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _build_release_repo(
        tmp_path,
        mode="strict",
        old_version="1.0.0",
        old_body=_KEEP,
        new_body=_KEEP + "def added(b: int) -> int:\n    return b\n",  # additive
    )
    # A pure addition is non-breaking, so even a patch passes under strict.
    _run_main(
        monkeypatch,
        tmp_path,
        package="widget",
        member_dir="core/widget",
        version="1.0.1",
    )


_LITERAL_OLD = 'from typing import Literal\n\nStatus = Literal["a", "b"]\n'
_LITERAL_NEW = 'from typing import Literal\n\nStatus = Literal["a", "b", "c"]\n'


def test_end_to_end_literal_growth_passes_at_minor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # A Literal type alias gaining members: the gate reports the changed value, the
    # additive-literal-growth filter drops it, so a minor under label-honesty at >=1.0 passes.
    _build_release_repo(
        tmp_path,
        mode="label-honesty",
        old_version="1.0.0",
        old_body=_LITERAL_OLD,
        new_body=_LITERAL_NEW,
    )
    _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="1.1.0")


_FIELD_DESC_OLD = (
    "from pydantic import Field\n"
    "class TurnSettings:\n"
    "    timeout_seconds = Field(default=None, gt=0, description='...old...')\n"
)
_FIELD_DESC_NEW = (
    "from pydantic import Field\n"
    "class TurnSettings:\n"
    "    timeout_seconds = Field(default=None, gt=0, description='...new...')\n"
)
_FIELD_DEFAULT_NEW = (
    "from pydantic import Field\n"
    "class TurnSettings:\n"
    "    timeout_seconds = Field(default=5, gt=0, description='...old...')\n"
)


def test_end_to_end_field_description_only_passes_at_patch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # Only a Field description changed: the gate reports the changed value, the
    # doc-only filter drops it, so even a patch under strict passes.
    _build_release_repo(
        tmp_path,
        mode="strict",
        old_version="1.0.0",
        old_body=_FIELD_DESC_OLD,
        new_body=_FIELD_DESC_NEW,
    )
    _run_main(
        monkeypatch,
        tmp_path,
        package="widget",
        member_dir="core/widget",
        version="1.0.1",
    )


def test_end_to_end_field_default_change_stays_breaking_at_patch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # A real Field default change is surface, so a patch under strict still fails.
    _build_release_repo(
        tmp_path,
        mode="strict",
        old_version="1.0.0",
        old_body=_FIELD_DESC_OLD,
        new_body=_FIELD_DEFAULT_NEW,
    )
    with pytest.raises(SystemExit):
        _run_main(
            monkeypatch,
            tmp_path,
            package="widget",
            member_dir="core/widget",
            version="1.0.1",
        )


# ---------------------------------------------------------- attribute-value rule
# The gate compares every public attribute's bound value expression itself, walking
# the same public-member tree griffe walks for its other breakages.


def _load_pair(tmp_path: Path, package: str, old_files: dict[str, str], new_files: dict[str, str]):
    for side, files in (("old", old_files), ("new", new_files)):
        for rel, body in files.items():
            path = tmp_path / side / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
    old = griffe.load(package, search_paths=[tmp_path / "old"], modules_collection=griffe.ModulesCollection())
    new = griffe.load(package, search_paths=[tmp_path / "new"], modules_collection=griffe.ModulesCollection())
    return old, new


_WALK_ALL = (
    '__all__ = ["ANN_ONLY", "Base", "Child", "LIMIT", "SAME", "SUB_CONST", "SubThing", "TurnSettings", "UNSET_LATER"'
)
_WALK_OLD = {
    "valpkg/__init__.py": (
        "from valpkg.base import Base\n"
        "from valpkg.sub import SUB_CONST, SubThing\n"
        f'{_WALK_ALL}, "GONE"]\n'
        "LIMIT = 1\n"
        "SAME = 1\n"
        "_PRIVATE = 1\n"
        "GONE = 1\n"
        "ANN_ONLY: int\n"
        "UNSET_LATER = 3\n"
        "class TurnSettings:\n"
        "    timeout = 5\n"
        "    def __init__(self) -> None:\n"
        "        self.inst = 1\n"
        "class Child(Base):\n"
        "    pass\n"
    ),
    "valpkg/sub.py": "SUB_CONST = 'a'\nclass SubThing:\n    attr = 1\n",
    "valpkg/base.py": "class Base:\n    inherited = 1\n",
}
_WALK_NEW = {
    "valpkg/__init__.py": (
        "from valpkg.base import Base\n"
        "from valpkg.sub import SUB_CONST, SubThing\n"
        f"{_WALK_ALL}]\n"
        "LIMIT = 2\n"
        "SAME = 1\n"
        "_PRIVATE = 2\n"
        "ANN_ONLY: int = 7\n"
        "UNSET_LATER: int\n"
        "class TurnSettings:\n"
        "    timeout = 6\n"
        "    def __init__(self) -> None:\n"
        "        self.inst = 2\n"
        "class Child(Base):\n"
        "    pass\n"
    ),
    "valpkg/sub.py": "SUB_CONST = 'b'\nclass SubThing:\n    attr = 2\n",
    "valpkg/base.py": "class Base:\n    inherited = 2\n",
}


def test_attribute_value_changes_walks_the_public_member_tree(tmp_path: Path):
    old, new = _load_pair(tmp_path, "valpkg", _WALK_OLD, _WALK_NEW)
    changes = sorted(
        (attribute.path, str(old_value), str(new_value))
        for attribute, old_value, new_value in api_gate_values._attribute_value_changes(old, new)
    )
    # Each change once, at its canonical path: a re-export is not reported again at the
    # alias, and the attribute ``Child`` inherits is reported once, at ``Base.inherited``.
    # The private ``_PRIVATE``, the unchanged ``SAME`` and the removed ``GONE`` are absent.
    assert changes == [
        ("valpkg.ANN_ONLY", "None", "7"),
        ("valpkg.LIMIT", "1", "2"),
        ("valpkg.TurnSettings.inst", "1", "2"),
        ("valpkg.TurnSettings.timeout", "5", "6"),
        ("valpkg.UNSET_LATER", "3", "None"),
        ("valpkg.base.Base.inherited", "1", "2"),
        ("valpkg.sub.SUB_CONST", "'a'", "'b'"),
        ("valpkg.sub.SubThing.attr", "1", "2"),
    ]


def test_attribute_value_changes_skips_unresolvable_aliases_and_kind_changes(tmp_path: Path):
    # A re-export of an object outside the loaded packages cannot be resolved, and an
    # attribute that became a function is griffe's kind-change finding: neither is a value change.
    exports = '__all__ = ["LIMIT", "outside"]\nfrom outside_pkg import outside\n'
    old, new = _load_pair(
        tmp_path,
        "kindpkg",
        {"kindpkg/__init__.py": exports + "LIMIT = 1\n"},
        {"kindpkg/__init__.py": exports + "def LIMIT() -> int:\n    return 2\n"},
    )
    assert list(api_gate_values._attribute_value_changes(old, new)) == []


def test_explain_value_change_uses_the_one_line_shape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    old, new = _load_pair(
        tmp_path,
        "fmtpkg",
        {"fmtpkg/__init__.py": "class TurnSettings:\n    timeout_seconds = 5\n\n\nX = 3\n"},
        {"fmtpkg/__init__.py": "class TurnSettings:\n    timeout_seconds = 6\n\n\nX: int\n"},
    )
    monkeypatch.chdir(tmp_path / "new")
    lines = sorted(
        api_gate_values._explain_value_change(*change) for change in api_gate_values._attribute_value_changes(old, new)
    )
    assert lines == [
        "fmtpkg/__init__.py:2: TurnSettings.timeout_seconds: Attribute value was changed: 5 -> 6",
        "fmtpkg/__init__.py:5: X: Attribute value was changed: 3 -> unset",
    ]


def test_end_to_end_constant_value_change_fails_at_patch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _build_release_repo(tmp_path, mode="strict", old_version="1.0.0", old_body="LIMIT = 1\n", new_body="LIMIT = 2\n")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="1.0.1")
    findings = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  - ")]
    assert len(findings) == 1
    assert findings[0].endswith("LIMIT: Attribute value was changed: 1 -> 2")


def test_end_to_end_constant_value_change_passes_at_major(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _build_release_repo(
        tmp_path, mode="label-honesty", old_version="1.0.0", old_body="LIMIT = 1\n", new_body="LIMIT = 2\n"
    )
    _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="2.0.0")
    out = capsys.readouterr().out
    assert "LIMIT: Attribute value was changed: 1 -> 2" in out
    assert out.rstrip().endswith("gate passes.")


def test_end_to_end_constant_losing_its_value_fails_at_patch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _build_release_repo(tmp_path, mode="strict", old_version="1.0.0", old_body="LIMIT = 1\n", new_body="LIMIT: int\n")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="1.0.1")
    findings = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  - ")]
    assert len(findings) == 1
    assert findings[0].endswith("LIMIT: Attribute value was changed: 1 -> unset")


def test_end_to_end_griffe_breakage_and_value_change_are_both_listed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _build_release_repo(
        tmp_path,
        mode="strict",
        old_version="1.0.0",
        old_body="LIMIT = 1\n" + _KEEP + _REMOVE,
        new_body="LIMIT = 2\n" + _KEEP,
    )
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="1.0.1")
    out = capsys.readouterr().out
    assert "2 breaking surface item(s)" in out
    findings = [line for line in out.splitlines() if line.startswith("  - ")]
    assert any("gone: Public object was removed" in line for line in findings)
    assert any(line.endswith("LIMIT: Attribute value was changed: 1 -> 2") for line in findings)


# ------------------------------------------------------------ fail-closed helpers


def test_pop_kwarg_absent_returns_none():
    import ast

    call = ast.parse("Field(default=1)", mode="eval").body
    assert isinstance(call, ast.Call)
    assert api_gate_values._pop_kwarg(call, "json_schema_extra") is None


def test_str_key_dict_duplicate_key_is_non_literal():
    import ast

    node = ast.parse("{'a': 1, 'a': 2}", mode="eval").body
    assert api_gate_values._str_key_dict(node) is None


@pytest.mark.parametrize(
    "expr",
    [
        "Option(default=None, help='x')",  # callee outside the schema-extra owners
        "Field('positional', description='x')",  # a positional argument is real surface
    ],
)
def test_wrapped_in_doc_field_rejects_non_forgivable(expr: str):
    import ast

    old = ast.parse("None", mode="eval").body
    new = ast.parse(expr, mode="eval").body
    assert isinstance(new, ast.Call)
    assert api_gate_values._is_wrapped_in_doc_field(old, new) is False


@pytest.mark.parametrize(
    "new",
    [
        "Field(description='d')",
        "Field(description='d', json_schema_extra={'title': 't'})",
    ],
)
def test_describing_a_required_field_is_not_breaking(new: str):
    # ``old`` None is an attribute that was only annotated: a required field with no default.
    assert api_gate_values._is_doc_only_call_change(None, new) is True


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("timedelta(days=1)", "Field(default=timedelta(days=1), description='d')"),
        ("frozenset({'a', 'b'})", "pydantic.Field(default=frozenset({'a', 'b'}), title='t')"),
    ],
)
def test_wrapping_a_call_default_into_a_doc_field_is_not_breaking(old: str, new: str):
    assert api_gate_values._is_doc_only_call_change(old, new) is True


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A default added to a required field changes what a consumer must pass.
        (None, "Field(default='x', description='d')"),
        (None, "Field(default=None, description='d')"),
        (None, "Field(default_factory=list, description='d')"),
        # The required marker is not a form the gate knows: a positional argument stays surface.
        (None, "Field(..., description='d')"),
        # A non-doc keyword added while describing a required field.
        (None, "Field(description='d', alias='y')"),
        # A changed call default, or a non-doc keyword added by the wrap.
        ("timedelta(days=1)", "Field(default=timedelta(days=2), description='d')"),
        ("timedelta(days=1)", "Field(default=timedelta(days=1), gt=0)"),
        ("frozenset({'a'})", "Field(default=frozenset({'a', 'b'}), description='d')"),
        # A Field that loses its default: the field becomes required.
        ("Field(default=1, description='d')", None),
    ],
)
def test_doc_field_wrap_that_changes_surface_stays_breaking(old: str | None, new: str | None):
    assert api_gate_values._is_doc_only_call_change(old, new) is False


def test_value_change_findings_forgive_only_doc_field_wraps(tmp_path: Path):
    head = "from datetime import timedelta\nfrom pydantic import Field\n__all__ = ['S']\nclass S:\n"
    old, new = _load_pair(
        tmp_path,
        "wrappkg",
        {"wrappkg/__init__.py": head + "    host: str\n    ttl = timedelta(days=1)\n    port: int\n"},
        {
            "wrappkg/__init__.py": head + "    host: str = Field(description='Host.')\n"
            "    ttl = Field(default=timedelta(days=1), description='Age.')\n"
            "    port: int = Field(default=1, description='Port.')\n"
        },
    )
    findings = api_gate_values.value_change_findings(old, new)
    assert [line.split(": ", 1)[1] for line in findings] == [
        "S.port: Attribute value was changed: None -> Field(default=1, description='Port.')"
    ]


def test_doc_only_call_change_literal_to_non_call_stays_breaking():
    # A literal replaced by a plain literal (not a call) is a real value change.
    assert api_gate_values._is_doc_only_call_change("1", "2") is False


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("{**base, 'a': 1}", "{**base, 'a': 1, 'b': 2}"),  # a ** spread is not a plain literal
        ("(1, 2)", "(1, *rest, 2)"),  # a starred element is not a plain literal
    ],
)
def test_additive_collection_growth_rejects_non_literal(old: str, new: str):
    assert api_gate_values._is_additive_collection_growth(old, new) is False


def test_additive_tuple_growth_is_not_breaking():
    assert api_gate_values._is_additive_collection_growth("(1, 2)", "(1, 2, 3)") is True


# ----------------------------------------------------------- main() gate reports


def test_main_first_release_passes_without_prior_tag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys):
    (tmp_path / ".github").mkdir(parents=True)
    (tmp_path / ".github" / "api-gate.yml").write_text("mode: label-honesty\n")
    src = tmp_path / "core" / "widget" / "src" / "widget"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text(_KEEP)
    _init_repo(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "release")
    _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="0.1.0")
    assert "first release" in capsys.readouterr().out


def test_main_reports_removed_top_level_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # A whole shipped top-level module dropped between the tag and the worktree is a
    # removal finding; a minor bump under label-honesty may not carry it.
    _write_pyproject(tmp_path / "core" / "widget", "widget")
    src_root = tmp_path / "core" / "widget" / "src"
    (src_root / "widget").mkdir(parents=True)
    (src_root / "widget" / "__init__.py").write_text(_KEEP)
    (src_root / "extra.py").write_text(_KEEP)
    (tmp_path / ".github").mkdir(parents=True)
    (tmp_path / ".github" / "api-gate.yml").write_text("mode: label-honesty\n")
    _init_repo(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "release")
    _git(tmp_path, "tag", "widget-v1.0.0")
    (src_root / "extra.py").unlink()
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, tmp_path, package="widget", member_dir="core/widget", version="1.1.0")


# ---------------------------------------------------- first-party inherited members
# A package's class inheriting from a base in another workspace member: both sides of
# the diff load the first-party dependency into the same griffe collection, so the
# inherited members resolve.

_BASE_WITH_TWO = "class Base:\n    kept: int = 0\n    extra: str = ''\n"
_BASE_WITH_ONE = "class Base:\n    kept: int = 0\n"


def _build_workspace(repo: Path, *, base_old: str, child_old: str) -> None:
    (repo / ".github").mkdir(parents=True)
    (repo / ".github" / "api-gate.yml").write_text("mode: label-honesty\n")
    (repo / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["core/*"]\nexclude = ["core/descriptor-only"]\n'
    )
    (repo / "core" / "descriptor-only").mkdir(parents=True)
    _write_pyproject(repo / "core" / "leaf", "leaf")
    _write_pyproject(repo / "core" / "basekit", "Base_Kit", ("leaf>=1",))
    _write_pyproject(repo / "core" / "child", "child", ("base-kit[extra]>=1,<2", "pydantic>=2"))
    leaf = repo / "core" / "leaf" / "src" / "leaf"
    leaf.mkdir(parents=True)
    (leaf / "__init__.py").write_text("class Root:\n    root: int = 0\n")
    base = repo / "core" / "basekit" / "src" / "base_kit"
    base.mkdir(parents=True)
    (base / "__init__.py").write_text(base_old)
    child = repo / "core" / "child" / "src" / "child"
    child.mkdir(parents=True)
    (child / "__init__.py").write_text(child_old)
    _init_repo(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release")
    _git(repo, "tag", "child-v1.0.0")


def test_first_party_dependencies_are_the_workspace_members_the_package_needs(tmp_path: Path):
    _build_workspace(tmp_path, base_old=_BASE_WITH_ONE, child_old="from base_kit import Base\n")
    deps = api_gate._first_party_dependencies(tmp_path / "core" / "child", tmp_path)
    # Transitive (the base's own first-party base resolves too), normalized names, no third party.
    assert deps == [("base-kit", "core/basekit/src"), ("leaf", "core/leaf/src")]


def test_first_party_dependencies_without_a_workspace_is_empty(tmp_path: Path):
    _write_pyproject(tmp_path / "core" / "widget", "widget", ("pydantic>=2",))
    assert api_gate._first_party_dependencies(tmp_path / "core" / "widget", tmp_path) == []


def test_first_party_dependencies_refuse_a_package_without_a_pyproject(tmp_path: Path):
    (tmp_path / "core" / "widget").mkdir(parents=True)
    with pytest.raises(SystemExit):
        api_gate._first_party_dependencies(tmp_path / "core" / "widget", tmp_path)


def test_end_to_end_a_field_moved_into_the_first_party_base_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _build_workspace(
        tmp_path,
        base_old=_BASE_WITH_ONE,
        child_old="from base_kit import Base\n\n\nclass Child(Base):\n    extra: str = ''\n",
    )
    (tmp_path / "core" / "basekit" / "src" / "base_kit" / "__init__.py").write_text(_BASE_WITH_TWO)
    (tmp_path / "core" / "child" / "src" / "child" / "__init__.py").write_text(
        "from base_kit import Base\n\n\nclass Child(Base):\n    pass\n"
    )
    # ``Child.extra`` is still there, inherited — a patch carries no breaking change.
    _run_main(monkeypatch, tmp_path, package="child", member_dir="core/child", version="1.0.1")


def test_end_to_end_a_member_removed_from_the_first_party_base_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _build_workspace(
        tmp_path,
        base_old=_BASE_WITH_TWO,
        child_old="from base_kit import Base\n\n\nclass Child(Base):\n    pass\n",
    )
    (tmp_path / "core" / "basekit" / "src" / "base_kit" / "__init__.py").write_text(_BASE_WITH_ONE)
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, tmp_path, package="child", member_dir="core/child", version="1.1.0")
    assert "Child.extra" in capsys.readouterr().out


def test_end_to_end_an_inherited_first_party_value_change_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    _build_workspace(
        tmp_path,
        base_old=_BASE_WITH_ONE,
        child_old="from base_kit import Base\n\n\nclass Child(Base):\n    pass\n",
    )
    (tmp_path / "core" / "basekit" / "src" / "base_kit" / "__init__.py").write_text("class Base:\n    kept: int = 1\n")
    # ``Child`` inherits ``kept`` from the first-party base, so its changed default is
    # part of the child package's surface: a patch may not carry it.
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, tmp_path, package="child", member_dir="core/child", version="1.0.1")
    findings = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  - ")]
    assert len(findings) == 1
    assert findings[0].endswith("Base.kept: Attribute value was changed: 0 -> 1")
