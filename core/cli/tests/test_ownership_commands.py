"""``tai ownership`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
import shlex

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli

_ROW = {"name": "weekly", "kind": "presets", "owner": "usr-1", "enabled": False}


def test_team_things_sends_each_owner_the_kind_and_the_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/ownership/team-things")
        assert request.url.params.multi_items() == [
            ("owner", "usr-1"),
            ("owner", "usr-2"),
            ("kind", "presets"),
            ("after_kind", "presets"),
            ("after_name", "daily"),
        ]
        return data_response({"items": [_ROW], "next": None})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "--json",
            "ownership",
            "team-things",
            "--owner",
            "usr-1",
            "--owner",
            "usr-2",
            "--kind",
            "presets",
            "--after",
            "presets",
            "daily",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["items"] == [_ROW]


def test_team_things_renders_a_row_per_record_and_the_option_that_reads_the_next_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.multi_items() == []
        return data_response({"items": [_ROW], "next": {"kind": "presets", "name": "week\x1b[31mly"}})

    result = run_cli(monkeypatch, handler, ["ownership", "team-things"])
    assert result.exit_code == 0, result.output
    header, _, row, last = result.output.splitlines()
    assert header.split() == ["kind", "name", "owner", "enabled"]
    assert row.split() == ["presets", "weekly", "usr-1", "false"]
    assert last == "next: --after presets 'week[31mly'"


def test_team_things_next_page_option_pastes_back_as_one_name(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {"items": [_ROW], "next": {"kind": "presets", "name": "my week's plan"}}
    result = run_cli(monkeypatch, lambda request: data_response(page), ["ownership", "team-things"])
    assert result.exit_code == 0, result.output
    last = result.output.splitlines()[-1]
    assert shlex.split(last) == ["next:", "--after", "presets", "my week's plan"]


def test_team_things_last_page_names_no_next_page(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(
        monkeypatch, lambda request: data_response({"items": [_ROW], "next": None}), ["ownership", "team-things"]
    )
    assert result.exit_code == 0, result.output
    assert "next:" not in result.output


def test_team_things_json_is_the_page_as_served(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {"items": [_ROW], "next": {"kind": "presets", "name": "weekly"}}
    result = run_cli(monkeypatch, lambda request: data_response(page), ["ownership", "team-things"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == page


@pytest.mark.parametrize(("argv", "body"), [([], {}), (["--to", "usr-2"], {"to": "usr-2"})], ids=["default", "to"])
def test_transfer_names_a_nested_record_as_its_path_and_sends_the_receiver(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], body: dict[str, str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.raw_path) == (
            "POST",
            b"/api/ownership/team-things/files/a/b.txt/transfer",
        )
        assert json.loads(request.content) == body
        return data_response(_ROW | {"transferred_by": "usr-0", "transferred_at": "2026-12-04T10:00:00Z"})

    result = run_cli(monkeypatch, handler, ["--json", "ownership", "transfer", "files", "a/b.txt", *argv])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["transferred_by"] == "usr-0"


def test_a_transfer_whose_former_owner_is_not_yet_told_prints_the_server_s_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "preset weekly is usr-2's now; its former owner is not yet told: the store is down"

    result = run_cli(
        monkeypatch, lambda request: error_response(text, 503), ["ownership", "transfer", "presets", "weekly"]
    )
    assert result.exit_code == 1
    assert result.stdout == ""
    assert text in result.stderr


@pytest.mark.parametrize("act", ["disable", "enable"])
def test_disable_and_enable_post_to_the_record_s_act(monkeypatch: pytest.MonkeyPatch, act: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", f"/api/ownership/team-things/presets/weekly/{act}")
        return data_response(_ROW | {"enabled": act == "enable"})

    result = run_cli(monkeypatch, handler, ["--json", "ownership", act, "presets", "weekly"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["enabled"] is (act == "enable")
