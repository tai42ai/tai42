"""The ``tai interactions`` remote command group, exercised against a fake
``/api/*`` server. The cancel command is the focus: its request shaping (a bodyless
POST to the per-interaction cancel door), its happy-path render, and a typed error
(conflict/not-found) surfacing as a non-zero exit carrying the server message.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, table_cell, visible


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


_UNREADABLE = {"interaction_id": "i9", "group_id": "g9", "error": "ValidationError: refused"}


@pytest.mark.parametrize("command", ["list", "pending"])
def test_both_lists_name_a_question_that_cannot_be_read_the_same_way(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    page = {"items": [], "total": 0, "page_size": 50, "next_cursor": None, "truncated": False}
    body = {**page, "unreadable": [_UNREADABLE]}

    result = run_cli(monkeypatch, lambda request: data_response(body), ["interactions", command])

    assert result.exit_code == 0, result.output
    [named] = [line for line in result.output.splitlines() if line.startswith("unreadable")]
    assert json.loads(named.removeprefix("unreadable")) == [_UNREADABLE]


def test_interactions_list_json_holds_a_question_that_cannot_be_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {"items": [], "total": 0, "page_size": 50, "next_cursor": None, "truncated": False}
    body = {**page, "unreadable": [_UNREADABLE]}

    result = run_cli(monkeypatch, lambda request: data_response(body), ["interactions", "list"], json_output=True)

    assert json.loads(result.output) == body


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


def test_interactions_answer_sends_the_json_value_as_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/interactions/i_123/answer")
        assert json.loads(request.content) == {"answer": {"size": 2}}
        return data_response({"interaction_id": "i_123", "status": "answered"})

    result = run_cli(monkeypatch, handler, ["interactions", "answer", "i_123", "--answer", '{"size": 2}'])
    assert result.exit_code == 0, result.output


def _question(**members: object) -> dict[str, object]:
    return {
        "interaction_id": "i1",
        "group_id": "g1",
        "question": "which?",
        "answer_format": "select",
        "created_at": "2026-12-04T10:00:00Z",
        "timeout_at": None,
        "channel": "inbox",
        **members,
    }


def _page(row: dict[str, object]) -> dict[str, object]:
    return {"items": [row], "total": 1, "page_size": 50, "next_cursor": None, "truncated": False}


def test_interactions_list_shows_the_question_beside_what_it_asks_for(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _page(_question(format_payload={"options": ["a", "b"]}, payload={"total": 3}))

    result = run_cli(monkeypatch, lambda request: data_response(page), ["interactions", "list"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0].split() == [
        "interaction_id",
        "question",
        "answer_format",
        "format_payload",
        "payload",
        "created_at",
        "timeout_at",
    ]
    assert json.loads(table_cell(result.output, "format_payload")) == {"options": ["a", "b"]}
    assert json.loads(table_cell(result.output, "payload")) == {"total": 3}


def test_interactions_list_leaves_a_payload_the_question_does_not_carry_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _page(_question(format_payload=None))

    result = run_cli(monkeypatch, lambda request: data_response(page), ["interactions", "list"])

    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "format_payload") == ""
    assert table_cell(result.output, "payload") == ""
    assert table_cell(result.output, "created_at") == "2026-12-04T10:00:00Z"


def test_interactions_list_json_is_the_page_as_served(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _page(_question(payload={"total": 3}))

    result = run_cli(monkeypatch, lambda request: data_response(page), ["interactions", "list"], json_output=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == page


@pytest.mark.parametrize(
    ("verb", "text"),
    [
        ("list", "List the questions waiting for your answer."),
        (
            "pending",
            "Print the parked (async) interactions awaiting an answer that you may read. The operator-only audit a "
            "watchdog reads to spot asks nearing or past their expiry. A question addressed to another person is "
            "left out, for an administrator too.",
        ),
        (
            "answer",
            "Answer a pending question: a value as JSON with --answer, or your reply as plain text with --text.",
        ),
        (
            "cancel",
            "Cancel a pending question: withdraw it without answering. A run paused on it will not resume; a "
            "run that waits for the answer is told at once that it was cancelled, and goes on; a session's agent is "
            "told the question was withdrawn. A question already answered or already withdrawn is a conflict. Example:",
        ),
    ],
)
def test_interactions_help_says_what_the_command_does(monkeypatch: pytest.MonkeyPatch, verb: str, text: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("help sends no request")

    result = run_cli(monkeypatch, handler, ["interactions", verb, "--help"])
    assert result.exit_code == 0, result.output
    assert text in visible(result.output)
