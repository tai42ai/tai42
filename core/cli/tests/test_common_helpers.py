"""Unit coverage for the shared command helpers in ``commands._common``.

The input parsers each own a usage-error contract the command wrappers rely on;
these exercise those contracts directly, with no server involved.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import cast

import pytest
import typer

from tai42_cli.commands import _common
from tai42_cli.context import AppContext


def test_app_context_rejects_uninitialized_context() -> None:
    # The root callback stashes an ``AppContext`` on ``ctx.obj``; anything else means
    # the command ran without initialization, which must fail loudly.
    ctx = cast("typer.Context", SimpleNamespace(obj=object()))
    with pytest.raises(RuntimeError, match="not initialized"):
        _common.app_context(ctx)


def test_parse_json_object_rejects_invalid_json() -> None:
    with pytest.raises(typer.BadParameter, match="valid JSON"):
        _common.parse_json_object("{not json", param_hint="--x")


def test_parse_json_object_rejects_non_object() -> None:
    with pytest.raises(typer.BadParameter, match="JSON object"):
        _common.parse_json_object("[1, 2]", param_hint="--x")


def test_parse_json_object_accepts_object() -> None:
    assert _common.parse_json_object('{"a": 1}', param_hint="--x") == {"a": 1}


def test_parse_json_value_rejects_invalid_json() -> None:
    with pytest.raises(typer.BadParameter, match="valid JSON"):
        _common.parse_json_value("{not json", param_hint="--x")


def test_parse_json_value_accepts_any_json() -> None:
    assert _common.parse_json_value("[1, 2]", param_hint="--x") == [1, 2]


def _kwargs(inline: str | None, kw: list[str]) -> dict[str, object]:
    hints = {"param_hint": "--kwargs", "file_param_hint": "--kwargs-file", "kw_param_hint": "--kw"}
    return _common.load_kwargs_arg(inline, None, kw, **hints)


def test_kwargs_merge_json_and_pairs_with_pair_override() -> None:
    # The base JSON object seeds the mapping; a ``--kw`` pair for the same key wins.
    result = _kwargs('{"a": 1, "b": 2}', ["b=3", "c=hello"])
    # ``3`` parses as JSON (an int), while the unquoted ``hello`` falls back to the string.
    assert result == {"a": 1, "b": 3, "c": "hello"}


@pytest.mark.parametrize("word", ["NaN", "Infinity", "-Infinity"])
def test_a_bare_word_that_is_not_json_stays_text_in_a_pair_and_is_refused_in_a_document(word: str) -> None:
    assert _kwargs(None, [f"ticker={word}"]) == {"ticker": word}
    with pytest.raises(typer.BadParameter, match=f"must be valid JSON: {word} is not JSON"):
        _common.parse_json_value(f'{{"ticker": {word}}}', param_hint="--kwargs")


@pytest.mark.parametrize("name", [".", ".."])
def test_seg_refuses_a_name_the_transport_would_remove(name: str) -> None:
    with pytest.raises(typer.BadParameter, match="cannot be sent as a name"):
        _common.seg(name)


def test_seg_encodes_a_name_as_one_segment() -> None:
    assert [_common.seg(name) for name in ("a/b", "../x", "...", "a b")] == ["a%2Fb", "..%2Fx", "...", "a%20b"]


def test_the_table_says_when_the_search_stopped_early(capsys: pytest.CaptureFixture[str]) -> None:
    _common.print_next_page({"items": [], "next_cursor": "c1", "truncated": True})
    assert capsys.readouterr().out.splitlines() == [
        "The search stopped early: more matches may exist.",
        "Next page: --cursor c1",
    ]
    _common.print_next_page({"items": [], "next_cursor": None, "truncated": False})
    assert capsys.readouterr().out == ""


def _emitted_then_notes(capsys: pytest.CaptureFixture[str], data: dict[str, object], *, json_output: bool) -> str:
    ctx_obj = AppContext(json_output=json_output, server_override=None, api_key_stdin=False, timeout_override=None)
    _common.emit_result_then_notes(ctx_obj, data)
    return capsys.readouterr().out


def test_the_notes_of_a_result_follow_its_table_one_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    noted = {"name": "greet", "notes": ["first  line", "second line"]}

    table = "field  value\n-----  -----\nname   greet\n"
    assert _emitted_then_notes(capsys, noted, json_output=False) == f"{table}first  line\nsecond line\n"
    assert _emitted_then_notes(capsys, {**noted, "notes": []}, json_output=False) == table


def test_the_notes_of_a_result_stay_in_its_json(capsys: pytest.CaptureFixture[str]) -> None:
    noted = {"name": "greet", "notes": ["first line"]}

    assert json.loads(_emitted_then_notes(capsys, noted, json_output=True)) == noted


def test_kwargs_reject_a_pair_without_equals() -> None:
    with pytest.raises(typer.BadParameter, match="key=value"):
        _kwargs(None, ["noequals"])


def test_echo_stderr_writes_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    _common.echo_stderr("heads up")
    captured = capsys.readouterr()
    assert captured.err.strip() == "heads up"
    assert captured.out == ""


def _ctx(*, json_output: bool = False):
    return cast("_common.AppContext", SimpleNamespace(json_output=json_output))


def test_emit_records_derives_columns_and_items_key_from_the_route(capsys: pytest.CaptureFixture[str]) -> None:
    # GET /api/system/kinds -> SystemKindsListing (a bare list of rows): the derived
    # columns are the row model's fields, and the un-enveloped list is the data.
    data = [{"kind": "backend", "state": "active", "plugin": "pg", "detail": "ok"}]
    _common.emit_records(_ctx(), data, route=("GET", "/api/system/kinds"))
    out = capsys.readouterr().out
    header = out.splitlines()[0].split()
    assert header == ["kind", "state", "plugin", "detail"]
    assert "backend" in out


def test_emit_records_derives_the_envelope_items_key(capsys: pytest.CaptureFixture[str]) -> None:
    # GET /api/notifications -> NotificationListing{notifications: [...]}: the derived
    # items_key pulls the row list out of the envelope for the table.
    data = {"notifications": [{"id": "n1", "message": "hi", "recipient": "alice"}]}
    _common.emit_records(_ctx(), data, route=("GET", "/api/notifications"))
    out = capsys.readouterr().out
    assert out.splitlines()[0].split()[0] == "id"
    assert "n1" in out


def test_emit_records_wraps_a_bare_scalar_row_under_the_value_column(capsys: pytest.CaptureFixture[str]) -> None:
    # GET /api/tools -> StringListResponse (a bare list of names): each scalar row is
    # wrapped under the single derived ``value`` column.
    _common.emit_records(_ctx(), ["echo", "weather"], route=("GET", "/api/tools"))
    out = capsys.readouterr().out
    assert out.splitlines()[0].strip() == "value"
    assert "echo" in out


def test_emit_records_keeps_explicit_columns_for_a_non_derivable_route(capsys: pytest.CaptureFixture[str]) -> None:
    data = {"providers": [{"id": "p1", "display_name": "P1", "kind": "oauth", "category": "chat"}]}
    _common.emit_records(_ctx(), data, ["id", "display_name"], items_key="providers")
    out = capsys.readouterr().out
    assert out.splitlines()[0].split() == ["id", "display_name"]


def test_emit_records_under_json_emits_the_raw_payload(capsys: pytest.CaptureFixture[str]) -> None:
    _common.emit_records(_ctx(json_output=True), ["echo"], route=("GET", "/api/tools"))
    assert capsys.readouterr().out.strip() == '[\n  "echo"\n]'


def test_emit_records_rejects_both_a_route_and_explicit_columns() -> None:
    with pytest.raises(ValueError, match="one or the other"):
        _common.emit_records(_ctx(), [], ["x"], route=("GET", "/api/tools"))


def test_emit_records_requires_a_route_or_columns() -> None:
    with pytest.raises(ValueError, match=r"route .* or an explicit columns"):
        _common.emit_records(_ctx(), [])


def test_emit_records_raises_on_a_route_with_no_table_entry() -> None:
    with pytest.raises(KeyError, match="no derived shape"):
        _common.emit_records(_ctx(), [], route=("GET", "/api/does-not-exist"))


def test_load_text_arg_returns_the_inline_text_as_written() -> None:
    assert _common.load_text_arg(".a | .b", None, param_hint="--m", file_param_hint="--m-file") == ".a | .b"


def test_load_text_arg_reads_a_file_as_written(tmp_path) -> None:
    source = tmp_path / "program.jq"
    source.write_bytes(b"{x: .y}\r\n\n")
    assert _common.load_text_arg(None, str(source), param_hint="--m", file_param_hint="--m-file") == "{x: .y}\r\n\n"


def test_load_text_arg_reads_stdin_for_dash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"{x: .y}")))
    assert _common.load_text_arg(None, "-", param_hint="--m", file_param_hint="--m-file") == "{x: .y}"


def test_load_text_arg_returns_none_when_neither_is_given() -> None:
    assert _common.load_text_arg(None, None, param_hint="--m", file_param_hint="--m-file") is None


def test_load_text_arg_refuses_both_sources(tmp_path) -> None:
    with pytest.raises(typer.BadParameter, match="give only one of --m or --m-file"):
        _common.load_text_arg(".", str(tmp_path / "p.jq"), param_hint="--m", file_param_hint="--m-file")


def test_load_text_arg_refuses_an_unreadable_file(tmp_path) -> None:
    with pytest.raises(typer.BadParameter, match="cannot read"):
        _common.load_text_arg(None, str(tmp_path / "missing.jq"), param_hint="--m", file_param_hint="--m-file")
