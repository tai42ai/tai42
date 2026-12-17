"""The ``tai interactions`` remote command group, exercised against a fake
``/api/*`` server. The cancel command is the focus: its request shaping (a bodyless
POST to the per-interaction cancel door), its happy-path render, and a typed error
(conflict/not-found) surfacing as a non-zero exit carrying the server message.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, visible


def test_interactions_cancel_posts_to_the_cancel_door(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/interactions/i_123/cancel"
        assert request.headers["x-api-key"] == "test-key"
        # A bodyless request — the interaction id is the whole request.
        assert request.content == b""
        return data_response({"interaction_id": "i_123", "status": "cancelled"})

    result = run_cli(monkeypatch, handler, ["interactions", "cancel", "i_123"])
    assert result.exit_code == 0, result.output
    assert "cancelled" in result.output


def test_interactions_cancel_json_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"interaction_id": "i_123", "status": "cancelled"})

    result = run_cli(monkeypatch, handler, ["interactions", "cancel", "i_123"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"interaction_id": "i_123", "status": "cancelled"}


def test_interactions_cancel_conflict_surfaces_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("Interaction already answered", 409)

    result = run_cli(monkeypatch, handler, ["interactions", "cancel", "i_123"])
    assert result.exit_code != 0
    assert "Interaction already answered" in visible(result.output)


def test_interactions_list_prints_a_table_ending_with_the_next_page_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {
        "items": [{"interaction_id": "i1", "question": "one?"}],
        "total": 2,
        "page_size": 1,
        "next_cursor": "TOKEN123",
        "truncated": False,
    }

    result = run_cli(monkeypatch, lambda request: data_response(page), ["interactions", "list", "--page-size", "1"])

    assert result.exit_code == 0, result.output
    shown = visible(result.output)
    assert "interaction_id" in shown
    assert "i1" in shown
    assert shown.rstrip().endswith("Next page: --cursor TOKEN123")


def test_interactions_list_last_page_prints_no_next_page_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {"items": [], "total": 0, "page_size": 50, "next_cursor": None, "truncated": False}

    result = run_cli(monkeypatch, lambda request: data_response(page), ["interactions", "list"])

    assert result.exit_code == 0, result.output
    assert "Next page" not in result.output


def test_interactions_answer_text_sends_the_reply_as_given_in_answer_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/interactions/i_123/answer"
        assert json.loads(request.content) == {"answer_text": '{"a": 1} '}
        return data_response({"interaction_id": "i_123", "status": "answered"})

    result = run_cli(monkeypatch, handler, ["interactions", "answer", "i_123", "--text", '{"a": 1} '])
    assert result.exit_code == 0, result.output


def test_interactions_answer_refused_reply_prints_the_server_s_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "answer does not match schema: as text, the reply is not of type 'number'"

    result = run_cli(
        monkeypatch, lambda request: error_response(refusal, 400), ["interactions", "answer", "i_123", "--text", "soon"]
    )
    assert result.exit_code != 0
    assert refusal in visible(result.output)


@pytest.mark.parametrize("options", [[], ["--answer", '"yes"', "--text", "yes"]], ids=["neither", "both"])
def test_interactions_answer_takes_exactly_one_of_answer_and_text(
    monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request is sent")

    result = run_cli(monkeypatch, handler, ["interactions", "answer", "i_123", *options])
    assert result.exit_code == 2
    assert "give one of --answer or --text" in visible(result.output)
