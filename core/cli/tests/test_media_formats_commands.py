"""``tai media-formats`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from tai42_cli.commands._common import COVERED_ROUTES

from .remote_harness import Handler, data_response, error_response, run_cli, table_cell, visible

_FORMATS = {
    "items": [
        {"format": "application/pdf", "label": "PDF", "kind": "document"},
        {"format": "image/png", "label": "PNG image", "kind": "image"},
    ]
}


def _conversion(owner: str | None, **changed: Any) -> dict[str, Any]:
    return {
        "owner": owner,
        "from_format": "application/pdf",
        "to_format": "text/plain",
        "tool": "acme_ocr",
        "file_argument": "document",
        "is_default": True,
        "declared_by": "usr-1",
        "declared_at": "2026-01-01T00:00:00Z",
        "loaded": True,
        "in_reach": True,
        **changed,
    }


def _place(*lines: tuple[str, str]) -> dict[str, Any]:
    return {
        "kind": "routes",
        "name": "alerts",
        "owner": "usr-1",
        "owner_display_name": "Alice Acme",
        "conversions": [
            {"from_format": source, "to_format": target, "tool": "acme_ocr", "loaded": True} for source, target in lines
        ],
        "editable": True,
        "target": "agent",
    }


def _answers(method: str, raw_path: str, payload: Any, *, body: Any = None) -> Handler:
    """A server that takes one request, at its address as sent and with its JSON body, and answers ``payload``."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.raw_path.decode()) == (method, raw_path)
        assert (json.loads(request.content) if request.content else None) == body
        return data_response(payload)

    return handler


def _cells(line: str) -> list[str]:
    return re.split(r"\s{2,}", line.strip())


_CONVERSION_HEADER = ["OWNER", "FROM", "TO", "TOOL", "FILE ARGUMENT", "DEFAULT", "LOADED"]
_PLACE_HEADER = ["KIND", "NAME", "OWNER", "CONVERTS"]


def test_the_commands_cover_the_ten_routes() -> None:
    pair = "{from_format}/{to_format}"
    assert {route for route in COVERED_ROUTES if route[1].startswith("/api/media-formats")} == {
        ("GET", "/api/media-formats"),
        ("GET", "/api/media-formats/conversions"),
        ("POST", "/api/media-formats/conversions"),
        ("PUT", f"/api/media-formats/conversions/{pair}/default"),
        ("DELETE", f"/api/media-formats/conversions/{pair}/{{tool}}"),
        ("POST", "/api/media-formats/my-conversions"),
        ("PUT", f"/api/media-formats/my-conversions/{pair}/default"),
        ("DELETE", f"/api/media-formats/my-conversions/{pair}/{{tool}}"),
        ("GET", "/api/media-formats/places"),
        ("PUT", "/api/media-formats/places/{kind}/{name}"),
    }


def test_list_prints_each_format_with_its_label_and_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _answers("GET", "/api/media-formats", _FORMATS), ["media-formats", "list"])
    assert result.exit_code == 0, result.output
    header, _, *rows = result.output.splitlines()
    assert _cells(header) == ["FORMAT", "LABEL", "KIND"]
    assert [_cells(row) for row in rows] == [
        ["application/pdf", "PDF", "document"],
        ["image/png", "PNG image", "image"],
    ]


def test_conversions_prints_the_owner_of_one_for_everyone_as_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {"items": [_conversion(None), _conversion("usr-1", tool="my_ocr", is_default=False, loaded=False)]}
    handler = _answers("GET", "/api/media-formats/conversions", listing)
    result = run_cli(monkeypatch, handler, ["media-formats", "conversions"])
    assert result.exit_code == 0, result.output
    header, _, *rows = result.output.splitlines()
    assert _cells(header) == _CONVERSION_HEADER
    assert [_cells(row) for row in rows] == [
        ["everyone", "application/pdf", "text/plain", "acme_ocr", "document", "true", "true"],
        ["usr-1", "application/pdf", "text/plain", "my_ocr", "document", "false", "false"],
    ]


@pytest.mark.parametrize(
    ("flags", "path", "owner"),
    [([], "my-conversions", "usr-1"), (["--for-everyone"], "conversions", None)],
)
def test_declare_adds_to_the_list_named_and_prints_the_conversion(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], path: str, owner: str | None
) -> None:
    body = {
        "from_format": "application/pdf",
        "to_format": "text/plain",
        "tool": "acme_ocr",
        "file_argument": None,
        "make_default": False,
    }
    handler = _answers("POST", f"/api/media-formats/{path}", _conversion(owner), body=body)
    args = ["media-formats", "declare", "acme_ocr", "application/pdf", "text/plain", *flags]
    result = run_cli(monkeypatch, handler, args)
    assert result.exit_code == 0, result.output
    header, _, row = result.output.splitlines()
    assert _cells(header) == _CONVERSION_HEADER
    assert _cells(row)[0] == ("everyone" if owner is None else owner)


def test_declare_sends_the_file_argument_and_the_wish_to_be_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {
        "from_format": "application/pdf",
        "to_format": "text/plain",
        "tool": "acme_ocr",
        "file_argument": "document",
        "make_default": True,
    }
    handler = _answers("POST", "/api/media-formats/my-conversions", _conversion("usr-1"), body=body)
    args = ["media-formats", "declare", "acme_ocr", "application/pdf", "text/plain"]
    result = run_cli(monkeypatch, handler, [*args, "--file-argument", "document", "--make-default"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("flags", "path", "owner"),
    [([], "my-conversions", "usr-1"), (["--for-everyone"], "conversions", None)],
)
def test_set_default_names_the_pair_in_the_address_and_prints_the_conversion(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], path: str, owner: str | None
) -> None:
    address = f"/api/media-formats/{path}/application%2Fpdf/text%2Fplain/default"
    handler = _answers("PUT", address, _conversion(owner), body={"tool": "acme_ocr"})
    args = ["media-formats", "set-default", "application/pdf", "text/plain", "acme_ocr", *flags]
    result = run_cli(monkeypatch, handler, args)
    assert result.exit_code == 0, result.output
    header, _, row = result.output.splitlines()
    assert _cells(header) == _CONVERSION_HEADER
    assert _cells(row)[0] == ("everyone" if owner is None else owner)


@pytest.mark.parametrize(("flags", "path"), [([], "my-conversions"), (["--for-everyone"], "conversions")])
def test_remove_names_the_pair_and_the_tool_in_the_address(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], path: str
) -> None:
    address = f"/api/media-formats/{path}/image%2Fsvg%2Bxml/text%2Fplain/acme_ocr"
    args = ["media-formats", "remove", "image/svg+xml", "text/plain", "acme_ocr", *flags]
    result = run_cli(monkeypatch, _answers("DELETE", address, {"removed": True}), args)
    assert result.exit_code == 0, result.output


def test_places_prints_each_place_with_its_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [("application/pdf", "text/plain"), ("text/csv", "image/png")]
    handler = _answers("GET", "/api/media-formats/places", {"items": [_place(*lines), _place()]})
    result = run_cli(monkeypatch, handler, ["media-formats", "places"])
    assert result.exit_code == 0, result.output
    header, _, *rows = result.output.splitlines()
    assert _cells(header) == _PLACE_HEADER
    assert [_cells(row) for row in rows] == [
        ["routes", "alerts", "Alice Acme", "application/pdf:text/plain, text/csv:image/png"],
        ["routes", "alerts", "Alice Acme"],
    ]


def test_places_set_sends_each_convert_as_a_line_and_prints_the_place(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [("application/pdf", "text/plain"), ("text/csv", "image/png")]
    body = {"conversions": [{"from_format": source, "to_format": target} for source, target in lines]}
    handler = _answers("PUT", "/api/media-formats/places/routes/ops%2Falerts", _place(*lines), body=body)
    converts = [arg for source, target in lines for arg in ("--convert", f"{source}:{target}")]
    result = run_cli(monkeypatch, handler, ["media-formats", "places", "set", "routes", "ops/alerts", *converts])
    assert result.exit_code == 0, result.output
    assert _cells(result.output.splitlines()[0]) == _PLACE_HEADER
    assert table_cell(result.output, "OWNER") == "Alice Acme"
    assert table_cell(result.output, "CONVERTS") == "application/pdf:text/plain, text/csv:image/png"


def test_places_set_without_a_convert_clears_the_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = _answers("PUT", "/api/media-formats/places/agents/assistant", _place(), body={"conversions": []})
    result = run_cli(monkeypatch, handler, ["media-formats", "places", "set", "agents", "assistant"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "CONVERTS") == ""


@pytest.mark.parametrize(
    ("args", "answer"),
    [
        (["list"], _FORMATS),
        (["conversions"], {"items": [_conversion(None)]}),
        (["declare", "acme_ocr", "application/pdf", "text/plain"], _conversion("usr-1")),
        (["set-default", "application/pdf", "text/plain", "acme_ocr"], _conversion("usr-1")),
        (["remove", "application/pdf", "text/plain", "acme_ocr"], {"removed": True}),
        (["places"], {"items": [_place(("application/pdf", "text/plain"))]}),
        (["places", "set", "routes", "alerts"], _place()),
    ],
    ids=["list", "conversions", "declare", "set-default", "remove", "places", "places set"],
)
def test_json_is_the_raw_answer(monkeypatch: pytest.MonkeyPatch, args: list[str], answer: Any) -> None:
    result = run_cli(monkeypatch, lambda _: data_response(answer), ["media-formats", *args], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == answer


def test_a_refusal_prints_the_server_s_words_and_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    words = "Name which of document, query gets the file."
    args = ["media-formats", "declare", "acme_ocr", "application/pdf", "text/plain"]
    result = run_cli(monkeypatch, lambda _: error_response(words, 400), args)
    assert result.exit_code == 1
    assert words in result.output


_FOR_EVERYONE = "Change the list for everyone instead of your own (administrators only)."


@pytest.mark.parametrize(
    ("command", "words"),
    [
        (["list"], ["List the formats a conversion may name."]),
        (["conversions"], ["List the conversions for everyone and your own."]),
        (
            ["declare"],
            [
                "Declare that a tool turns one format into another.",
                "The argument the file's link is given to, where the tool takes several.",
                "Make it the default where the pair has one already.",
                _FOR_EVERYONE,
            ],
        ),
        (["set-default"], ["Make a tool the default of a pair.", _FOR_EVERYONE]),
        (["remove"], ["Remove a conversion.", _FOR_EVERYONE]),
        (["places"], ["List the routes, agent templates and presets that can convert files."]),
        (["places", "set"], ["Set which files a route, an agent template or a preset converts."]),
    ],
    ids=["list", "conversions", "declare", "set-default", "remove", "places", "places set"],
)
def test_the_help_words(monkeypatch: pytest.MonkeyPatch, command: list[str], words: list[str]) -> None:
    result = run_cli(monkeypatch, lambda _: error_response("unreached", 500), ["media-formats", *command, "--help"])
    assert result.exit_code == 0, result.output
    for sentence in words:
        assert sentence in visible(result.output)
