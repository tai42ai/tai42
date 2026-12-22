"""Every list of an owned kind shows ``visibility`` and ``enabled`` beside the owner."""

from __future__ import annotations

import httpx
import pytest

from tai42_cli.commands._route_columns import ROUTE_TABLE_SHAPES

from .remote_harness import data_response, run_cli

_OWNED_KIND_LISTS = [
    ("GET", "/api/presets"),
    ("GET", "/api/storage/resources"),
    ("GET", "/api/schedules"),
    ("GET", "/api/hooks"),
    ("GET", "/api/hooks/trigger-links"),
    ("GET", "/api/conversations"),
]


@pytest.mark.parametrize("route", _OWNED_KIND_LISTS, ids=[path for _method, path in _OWNED_KIND_LISTS])
def test_the_list_shows_visibility_and_enabled_beside_the_owner(route: tuple[str, str]) -> None:
    columns = ROUTE_TABLE_SHAPES[route].columns
    placed = sorted(columns.index(column) for column in ("owner", "visibility", "enabled"))
    assert placed == list(range(placed[0], placed[0] + 3))


def test_the_schedules_list_shows_paused_beside_the_enabled_flag() -> None:
    columns = ROUTE_TABLE_SHAPES[("GET", "/api/schedules")].columns
    assert columns.index("enabled") - columns.index("paused") == 1


def test_storage_list_renders_each_file_with_its_owner_visibility_and_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {
        "id": "docs/report.pdf",
        "owner": "alice",
        "visibility": "shared",
        "enabled": False,
        "shared_with": "*",
        "runs_as": None,
        "runs_as_fingerprint": None,
        "transferred_by": None,
        "transferred_at": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/storage/resources"
        return data_response({"resources": [row]})

    result = run_cli(monkeypatch, handler, ["storage", "list"], json_output=False)
    assert result.exit_code == 0, result.output
    header = result.output.splitlines()[0].split()
    assert header[:3] == ["owner", "visibility", "enabled"]
    assert "docs/report.pdf" in result.output
    assert "alice" in result.output
