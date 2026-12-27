"""``tai runs`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import DOWNLOAD_BODIES, data_response, error_response, run_cli, table_cell, visible

_FULL_ROW = {
    "runId": "run_1",
    "kind": "tool",
    "door": "mcp",
    "principal": "alice",
    "key": "k_1",
    "tool": "echo",
    "preset": "assistant",
    "version": 3,
    "outcome": "error",
    "error": "it broke",
    "startedAt": "2026-12-04T10:00:00Z",
    "endedAt": "2026-12-04T10:00:05Z",
    "costUsd": 0.5,
    "inputTokens": 12,
    "outputTokens": 34,
    "traceId": "t_9",
    "session": "s_1",
    "turn": 2,
    "interactionId": "i_42",
    "attempts": [{"attempt": 1, "outcome": "success"}],
    "calls": [{"call_id": "call_8"}],
    "connections": [{"connection_id": "c_5", "shared": False}],
    "resumedInteractions": ["i_7"],
}


def test_runs_list_shows_the_named_columns_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/runs")
        return data_response({"items": [_FULL_ROW], "next_cursor": None})

    result = run_cli(monkeypatch, handler, ["runs", "list"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0].split() == [
        "runId",
        "kind",
        "door",
        "principal",
        "key",
        "tool",
        "preset",
        "version",
        "session",
        "turn",
        "outcome",
        "startedAt",
        "endedAt",
        "costUsd",
        "inputTokens",
        "outputTokens",
        "attempts",
        "connections",
    ]
    assert table_cell(result.output, "principal") == "alice"
    assert table_cell(result.output, "session") == "s_1"
    assert json.loads(table_cell(result.output, "attempts")) == [{"attempt": 1, "outcome": "success"}]
    assert "Next page" not in result.output


@pytest.mark.parametrize(
    ("entries", "cell"),
    [
        ([], ""),
        ([{"connection_id": "c_1", "shared": False}, {"connection_id": "c_2", "shared": False}], "2"),
        (
            [
                {"connection_id": "c_1", "shared": True},
                {"connection_id": "c_2", "shared": False},
                {"connection_id": "c_3", "shared": True},
            ],
            "3 (2 shared)",
        ),
        ([{"setting": "MODEL_TOKEN"}], "setting MODEL_TOKEN"),
        ([{"setting": "MODEL_TOKEN"}, {"connection_id": "c_1", "shared": True}], "1 (1 shared), setting MODEL_TOKEN"),
    ],
    ids=["none", "own", "shared", "setting", "both"],
)
def test_runs_list_words_the_connections_a_run_used(
    monkeypatch: pytest.MonkeyPatch, entries: list[dict[str, object]], cell: str
) -> None:
    page = {"items": [{"runId": "run_1", "connections": entries}], "next_cursor": None}

    result = run_cli(monkeypatch, lambda request: data_response(page), ["runs", "list"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "connections") == cell


@pytest.mark.parametrize("absent", [{}, {"principal": None, "connections": None}], ids=["missing", "null"])
def test_runs_list_leaves_the_fields_a_facts_only_row_lacks_empty(
    monkeypatch: pytest.MonkeyPatch, absent: dict[str, None]
) -> None:
    page = {"items": [{"runId": "run_1", "kind": "tool", "outcome": "success", **absent}], "next_cursor": None}

    result = run_cli(monkeypatch, lambda request: data_response(page), ["runs", "list"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "principal") == ""
    assert table_cell(result.output, "outcome") == "success"
    assert table_cell(result.output, "connections") == ""


def test_runs_list_help_says_what_it_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("help sends no request")

    result = run_cli(monkeypatch, handler, ["runs", "list", "--help"])
    assert result.exit_code == 0, result.output
    assert "List the runs you may read, newest first." in visible(result.output)


def test_runs_list_prints_the_flag_that_reads_the_next_page(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"items": [{"runId": "run_1"}], "next_cursor": "Y3Vyc29y"})

    result = run_cli(monkeypatch, handler, ["runs", "list"])
    assert result.exit_code == 0, result.output
    assert result.output.rstrip().endswith("Next page: --cursor Y3Vyc29y")


def test_runs_list_json_is_the_page_as_served(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"items": [_FULL_ROW], "next_cursor": "Y3Vyc29y"})

    result = run_cli(monkeypatch, handler, ["runs", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"items": [_FULL_ROW], "next_cursor": "Y3Vyc29y"}


def test_runs_list_passes_all_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/runs"
        params = request.url.params
        assert params.get("preset") == "assistant"
        assert params.get("version") == "3"
        assert params.get("principal") == "u1"
        assert params.get("session") == "s1"
        assert params.get("interaction") == "i1"
        assert params.get("outcome") == "aborted"
        assert params.get("from") == "2026-01-01T00:00:00Z"
        assert params.get("to") == "2026-02-01T00:00:00Z"
        assert params.get("cursor") == "Y3Vyc29y"
        assert params.get("page_size") == "25"
        return data_response({"items": [{"runId": "run_9", "outcome": "aborted"}], "next_cursor": None})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "runs",
            "list",
            "--preset",
            "assistant",
            "--version",
            "3",
            "--principal",
            "u1",
            "--session",
            "s1",
            "--interaction",
            "i1",
            "--outcome",
            "aborted",
            "--from",
            "2026-01-01T00:00:00Z",
            "--to",
            "2026-02-01T00:00:00Z",
            "--cursor",
            "Y3Vyc29y",
            "--page-size",
            "25",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "run_9" in result.output


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_runs_list_export_downloads_the_filtered_list_raw(monkeypatch: pytest.MonkeyPatch, fmt: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/runs/export"
        assert request.url.params.get("format") == fmt
        assert request.url.params.get("outcome") == "error"
        assert "cursor" not in request.url.params
        return httpx.Response(200, text="runId,kind\nrun_1,tool\n", headers={"content-type": "text/csv"})

    result = run_cli(monkeypatch, handler, ["runs", "list", "--outcome", "error", "--export", "--format", fmt])
    assert result.exit_code == 0, result.output
    assert "run_1,tool" in result.output


@pytest.mark.parametrize("body", DOWNLOAD_BODIES.values(), ids=DOWNLOAD_BODIES)
def test_runs_list_export_writes_the_bytes_the_server_sent(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    result = run_cli(monkeypatch, lambda r: httpx.Response(200, content=body), ["runs", "list", "--export"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == body


@pytest.mark.parametrize("paging", [["--cursor", "Y3Vyc29y"], ["--page-size", "10"]])
def test_runs_list_export_refuses_the_paging_flags(monkeypatch: pytest.MonkeyPatch, paging: list[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a refused export sends no request")

    result = run_cli(monkeypatch, handler, ["runs", "list", "--export", *paging])
    assert result.exit_code == 2
    assert "drop --cursor and --page-size" in result.output


def test_runs_list_export_prints_the_bound_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("the export exceeds TAI_RUNS_EXPORT_MAX_ROWS (10000); narrow the filters", 413)

    result = run_cli(monkeypatch, handler, ["runs", "list", "--export"])
    assert result.exit_code != 0
    assert "TAI_RUNS_EXPORT_MAX_ROWS" in result.output


def test_runs_prune(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/runs/prune"
        return data_response({"retention_days": 30, "pruned_count": 4})

    result = run_cli(monkeypatch, handler, ["runs", "prune"])
    assert result.exit_code == 0, result.output
    assert "4" in result.output


def test_runs_list_refuses_the_format_without_the_export(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a refused list sends no request")

    result = run_cli(monkeypatch, handler, ["runs", "list", "--format", "json"])
    assert result.exit_code == 2
    assert "--format applies only with --export" in result.output


def test_runs_list_export_without_a_format_leaves_the_servers_default(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/runs/export"
        assert "format" not in request.url.params
        return httpx.Response(200, text="runId,kind\n", headers={"content-type": "text/csv"})

    result = run_cli(monkeypatch, handler, ["runs", "list", "--export"])
    assert result.exit_code == 0, result.output
