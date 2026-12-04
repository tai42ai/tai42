"""``tai ownership`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, run_cli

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


def test_team_things_renders_a_row_per_record(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.multi_items() == []
        return data_response({"items": [_ROW], "next": {"kind": "presets", "name": "weekly"}})

    result = run_cli(monkeypatch, handler, ["ownership", "team-things"])
    assert result.exit_code == 0, result.output
    for cell in ("weekly", "presets", "usr-1"):
        assert cell in result.output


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


@pytest.mark.parametrize("act", ["disable", "enable"])
def test_disable_and_enable_post_to_the_record_s_act(monkeypatch: pytest.MonkeyPatch, act: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", f"/api/ownership/team-things/presets/weekly/{act}")
        return data_response(_ROW | {"enabled": act == "enable"})

    result = run_cli(monkeypatch, handler, ["--json", "ownership", act, "presets", "weekly"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["enabled"] is (act == "enable")
