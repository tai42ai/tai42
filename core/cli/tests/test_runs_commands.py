"""``tai runs`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli


def test_runs_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/runs"
        return data_response(
            {
                "items": [
                    {
                        "runId": "run_1",
                        "kind": "tool",
                        "door": "mcp",
                        "principal": "alice",
                        "key": "k_1",
                        "preset": "assistant",
                        "outcome": "parked",
                        "interactionId": "i_42",
                        "connections": [{"connection_id": "c_5", "shared": False}],
                        "resumedInteractions": ["i_7"],
                    }
                ],
                "next_cursor": None,
            }
        )

    result = run_cli(monkeypatch, handler, ["runs", "list"])
    assert result.exit_code == 0, result.output
    assert "run_1" in result.output
    assert "i_42" in result.output  # the lifecycle-correlation column is listed
    assert "i_7" in result.output  # the resumed-interaction column is listed
    assert "alice" in result.output  # the principal column is listed
    assert "k_1" in result.output  # the key column is listed
    assert "c_5" in result.output  # the connections column is listed
    assert "Next page" not in result.output


def test_runs_list_prints_the_flag_that_reads_the_next_page(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"items": [{"runId": "run_1"}], "next_cursor": "Y3Vyc29y"})

    result = run_cli(monkeypatch, handler, ["runs", "list"])
    assert result.exit_code == 0, result.output
    assert result.output.rstrip().endswith("Next page: --cursor Y3Vyc29y")


def test_runs_list_json_is_the_page_as_served(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"items": [], "next_cursor": "Y3Vyc29y"})

    result = run_cli(monkeypatch, handler, ["runs", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert "Next page" not in result.output
    assert '"next_cursor": "Y3Vyc29y"' in result.output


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
        assert params.get("from") == "2026-01-01T00:00:00"
        assert params.get("to") == "2026-02-01T00:00:00"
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
            "2026-01-01T00:00:00",
            "--to",
            "2026-02-01T00:00:00",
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
