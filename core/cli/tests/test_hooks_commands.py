"""``tai hooks`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from tai42_contract.hooks import HookRegister

from .ascii_locale import run_cli_under_ascii_locale
from .remote_harness import data_response, error_response, printed_examples, run_cli, table_cell, visible


@pytest.mark.parametrize(
    "body",
    [
        {"name": "h1", "topic": "gh", "target_kind": "tool", "target_name": "notify"},
        {
            "name": "h1",
            "topic": "gh",
            "target_kind": "agent",
            "target_name": "relay",
            "input": {"text": "an event arrived"},
            "start_expr": {"content": "{text: .body.title}"},
        },
        {"name": "h1", "topic": "gh", "target_kind": "session", "target_name": "sess-1"},
        {"name": "h1", "topic": "gh", "target_kind": "tool", "target_name": "notify", "run_max_attempts": 2},
    ],
)
def test_hooks_register_sends_the_whole_body(monkeypatch: pytest.MonkeyPatch, body: dict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/hooks"
        assert json.loads(request.content) == body
        return data_response({"registered": True, "name": "h1"})

    result = run_cli(monkeypatch, handler, ["hooks", "register", "--params", json.dumps(body)])
    assert result.exit_code == 0, result.output


def test_hooks_register_s_printed_example_runs_as_pasted(monkeypatch: pytest.MonkeyPatch) -> None:
    body: dict = {}

    [example] = printed_examples(monkeypatch, "hooks", "register")
    result = run_cli(monkeypatch, _capture_hook_register(body), example)

    assert result.exit_code == 0, result.output
    assert body == {"name": "h1", "topic": "gh", "target_kind": "tool", "target_name": "notify", "runs_as": "svc"}


def test_hooks_register_s_printed_start_expr_is_one_a_hook_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    printed = run_cli(monkeypatch, _capture_hook_register({}), ["hooks", "register", "--help"])
    assert printed.exit_code == 0, printed.output
    [field] = re.findall(r'``("start_expr":.+?)``', visible(printed.output))

    body = {"name": "h1", "topic": "gh", "target_kind": "tool", "target_name": "notify", **json.loads(f"{{{field}}}")}
    hook = HookRegister.model_validate(body)

    assert hook.start_expr is not None
    assert hook.start_expr.content == ".body"


def test_hooks_verifiers_lists_names(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/hooks/verifiers"
        return data_response(["github_hmac", "shared_secret"])

    result = run_cli(monkeypatch, handler, ["hooks", "verifiers"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ["github_hmac", "shared_secret"]


def test_hooks_verifiers_prints_one_row_per_name(monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["github_hmac", "shared_secret"]
    result = run_cli(monkeypatch, lambda _request: data_response(names), ["hooks", "verifiers"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.strip() == "value"
    assert [row.strip() for row in printed] == names


def _trigger_link_reply(topic: str = "events") -> dict:
    return {
        "name": "trg-link-deadbeef",
        "trigger_path": "/trigger/SECRET",
        "token": "SECRET",
        "topic": topic,
        "expires_at": None,
    }


def test_hooks_trigger_links_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/hooks/trigger-links"
        return data_response(
            {"items": [{"name": "l1", "topic": "events", "expires_at": None, "token_hash_prefix": "abc"}], "total": 1}
        )

    result = run_cli(monkeypatch, handler, ["hooks", "trigger-links"])
    assert result.exit_code == 0, result.output
    assert "l1" in result.output


def test_hooks_create_trigger_link_timed_composes_absolute_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/hooks/trigger-links"
        assert json.loads(request.content) == {
            "topic": "events",
            "runs_as": "svc-events",
            "ttl_seconds": 3600,
            "require_api_key": False,
        }
        return data_response(_trigger_link_reply())

    result = run_cli(
        monkeypatch,
        handler,
        ["hooks", "create-trigger-link", "events", "--runs-as", "svc-events", "--ttl", "3600"],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["url"] == "http://testserver/trigger/SECRET"


def test_hooks_create_trigger_link_permanent_null_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {
            "topic": "events",
            "runs_as": "svc-events",
            "ttl_seconds": None,
            "require_api_key": False,
        }
        return data_response(_trigger_link_reply())

    result = run_cli(
        monkeypatch, handler, ["hooks", "create-trigger-link", "events", "--runs-as", "svc-events", "--permanent"]
    )
    assert result.exit_code == 0, result.output


def test_hooks_create_trigger_link_params_land_in_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["tool_kwargs"] == {"example_config_kwargs": {"x": 1}}
        assert body["name"] == "mylink"
        assert body["runs_as"] == "svc-events"
        assert body["require_api_key"] is True
        return data_response(_trigger_link_reply())

    result = run_cli(
        monkeypatch,
        handler,
        [
            "hooks",
            "create-trigger-link",
            "events",
            "--runs-as",
            "svc-events",
            "--permanent",
            "--require-api-key",
            "--name",
            "mylink",
            "--params",
            '{"example_config_kwargs":{"x":1}}',
        ],
    )
    assert result.exit_code == 0, result.output


def test_hooks_create_trigger_link_requires_neither_flag_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        return data_response(_trigger_link_reply())

    result = run_cli(monkeypatch, handler, ["hooks", "create-trigger-link", "events", "--runs-as", "svc-events"])
    # Neither flag → a loud usage error (no silent default), never a request.
    assert result.exit_code != 0


def test_hooks_create_trigger_link_both_flags_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        return data_response(_trigger_link_reply())

    result = run_cli(
        monkeypatch,
        handler,
        ["hooks", "create-trigger-link", "events", "--runs-as", "svc-events", "--ttl", "60", "--permanent"],
    )
    # Both flags → a loud usage error, never a request.
    assert result.exit_code != 0


def test_hooks_create_trigger_link_trailing_slash_base_no_double_slash(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(_trigger_link_reply())

    result = run_cli(
        monkeypatch,
        handler,
        [
            "--server",
            "http://testserver/",
            "hooks",
            "create-trigger-link",
            "events",
            "--runs-as",
            "svc-events",
            "--permanent",
        ],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["url"] == "http://testserver/trigger/SECRET"


def test_hooks_delete_trigger_link(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/hooks/trigger-links/mylink"
        return data_response({"removed": True, "name": "mylink"})

    result = run_cli(monkeypatch, handler, ["hooks", "delete-trigger-link", "mylink"])
    assert result.exit_code == 0, result.output


def test_hooks_list_filters_by_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/hooks"
        assert request.url.params.get("topic") == "github"
        return data_response(
            {"items": [{"name": "h1", "topic": "github", "target_kind": "tool", "target_name": "notify"}]}
        )

    result = run_cli(monkeypatch, handler, ["hooks", "list", "--topic", "github"])
    assert result.exit_code == 0, result.output
    assert "h1" in result.output


def test_hooks_list_shows_a_session_targeted_hooks_kind_and_session(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/hooks"
        return data_response(
            {"items": [{"name": "h1", "topic": "github", "target_kind": "session", "target_name": "sess-7"}]}
        )

    result = run_cli(monkeypatch, handler, ["hooks", "list"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "target_kind") == "session"
    assert table_cell(result.output, "target_name") == "sess-7"


def test_hooks_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/hooks/h1"
        return data_response({"deleted": True})

    result = run_cli(monkeypatch, handler, ["hooks", "delete", "h1"])
    assert result.exit_code == 0, result.output


def test_hooks_set_verifier_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/hooks/topics/github/verifier"
        assert json.loads(request.content) == {"verifier": "github_hmac", "config": {"secret_env": "GH"}}
        return data_response({"bound": True})

    result = run_cli(
        monkeypatch,
        handler,
        ["hooks", "set-verifier", "github", "--verifier", "github_hmac", "--config", '{"secret_env":"GH"}'],
    )
    assert result.exit_code == 0, result.output


def test_hooks_set_verifier_s_printed_example_binds_a_verifier_with_its_config(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("PUT", "/api/hooks/topics/github/verifier")
        bodies.append(json.loads(request.content))
        return data_response({"bound": True})

    [example] = printed_examples(monkeypatch, "hooks", "set-verifier")
    result = run_cli(monkeypatch, handler, example)

    assert result.exit_code == 0, result.output
    assert bodies == [{"verifier": "github", "config": {"secret_env": "GITHUB_WEBHOOK_SECRET"}}]


def test_hooks_delete_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/hooks/topics/github/verifier"
        return data_response({"removed": True})

    result = run_cli(monkeypatch, handler, ["hooks", "delete-verifier", "github"])
    assert result.exit_code == 0, result.output


def _capture_hook_register(seen: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/hooks"
        seen.update(json.loads(request.content))
        return data_response({"name": "h1", "registered": True})

    return handler


def test_hooks_register_reads_params_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    params_file = tmp_path / "params.json"
    params_file.write_text('{"name":"h1","topic":"gh","target_kind":"tool","target_name":"notify","runs_as":"svc"}')
    seen: dict = {}
    result = run_cli(
        monkeypatch, _capture_hook_register(seen), ["hooks", "register", "--params-file", str(params_file)]
    )
    assert result.exit_code == 0, result.output
    assert seen["runs_as"] == "svc"


def test_hooks_register_reads_params_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_hook_register(seen),
        ["hooks", "register", "--params-file", "-"],
        stdin='{"name":"h1","topic":"gh","target_kind":"tool","target_name":"notify","runs_as":"svc"}',
    )
    assert result.exit_code == 0, result.output
    assert seen["topic"] == "gh"


@pytest.mark.parametrize("params_file", ["file", "-"])
def test_hooks_register_reads_params_as_utf8_whatever_the_locale(tmp_path, params_file: str) -> None:
    params = '{"name":"h1","topic":"caf\u00e9","target_kind":"tool","target_name":"notify","runs_as":"svc"}'.encode()
    (tmp_path / "file").write_bytes(params)
    source = str(tmp_path / "file") if params_file == "file" else "-"

    exit_code, output, bodies = run_cli_under_ascii_locale(["hooks", "register", "--params-file", source], stdin=params)

    assert exit_code == 0, output
    assert [body["topic"] for body in bodies] == ["caf\u00e9"]


def test_hooks_register_rejects_both_params_and_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    params_file = tmp_path / "params.json"
    params_file.write_text("{}")
    result = run_cli(
        monkeypatch,
        _capture_hook_register({}),
        ["hooks", "register", "--params", "{}", "--params-file", str(params_file)],
    )
    assert result.exit_code != 0
    assert "--params-file" in result.output


def test_hooks_register_rejects_neither_params_nor_file(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _capture_hook_register({}), ["hooks", "register"])
    assert result.exit_code != 0
    assert "--params" in result.output


def test_hooks_register_runs_as_lands_in_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_hook_register(seen),
        [
            "hooks",
            "register",
            "--params",
            '{"name":"h1","topic":"gh","target_kind":"tool","target_name":"notify"}',
            "--runs-as",
            "svc",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen == {"name": "h1", "topic": "gh", "target_kind": "tool", "target_name": "notify", "runs_as": "svc"}


def test_hooks_register_rejects_runs_as_in_both_the_flag_and_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_hook_register(seen),
        ["hooks", "register", "--params", '{"name":"h1","topic":"gh","runs_as":"svc"}', "--runs-as", "svc"],
    )
    assert result.exit_code != 0
    assert "give runs_as through --runs-as or the body, not both" in visible(result.output)
    assert seen == {}


def _capture_trigger_link(seen: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/hooks/trigger-links"
        seen.update(json.loads(request.content))
        return data_response({"name": "lnk", "topic": "events", "trigger_path": "/x/tok", "expires_at": None})

    return handler


def test_create_trigger_link_reads_params_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    params_file = tmp_path / "p.json"
    params_file.write_text('{"p":"hi"}')
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_trigger_link(seen),
        [
            "hooks",
            "create-trigger-link",
            "events",
            "--runs-as",
            "svc",
            "--permanent",
            "--params-file",
            str(params_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["tool_kwargs"] == {"p": "hi"}


def test_create_trigger_link_reads_params_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_trigger_link(seen),
        ["hooks", "create-trigger-link", "events", "--runs-as", "svc", "--permanent", "--params-file", "-"],
        stdin='{"p":"hi"}',
    )
    assert result.exit_code == 0, result.output
    assert seen["tool_kwargs"] == {"p": "hi"}


def test_create_trigger_link_rejects_both_params_and_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    params_file = tmp_path / "p.json"
    params_file.write_text("{}")
    result = run_cli(
        monkeypatch,
        _capture_trigger_link({}),
        [
            "hooks",
            "create-trigger-link",
            "events",
            "--runs-as",
            "svc",
            "--permanent",
            "--params",
            "{}",
            "--params-file",
            str(params_file),
        ],
    )
    assert result.exit_code != 0
    assert "--params-file" in result.output


# -- hook runs ----------------------------------------------------------------

_RUN = {
    "id": "r1",
    "topic": "events",
    "hook": "h1",
    "status": "failed",
    "attempts": 1,
    "next_attempt_at": None,
    "acted": "start",
    "acted_ids": [],
    "claim_intent": None,
    "last_error": "interrupted after the hook acted (start)",
    "last_error_kind": "unknown",
    "created_at": "2026-01-01T00:00:00Z",
    "failed_at": "2026-01-01T00:00:01Z",
}


def test_hook_runs_list_passes_its_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/hook-runs"
        assert dict(request.url.params) == {"status": "failed", "page_size": "10", "cursor": "ZmFpbGVk"}
        return data_response({"items": [_RUN], "next_cursor": None, "outstanding": 0, "failed": 1})

    result = run_cli(
        monkeypatch,
        handler,
        ["hooks", "runs", "list", "--status", "failed", "--page-size", "10", "--cursor", "ZmFpbGVk"],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["failed"] == 1
    assert body["items"][0]["acted"] == "start"


def test_hook_runs_list_renders_a_table_of_the_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {}
        return data_response({"items": [_RUN], "next_cursor": None, "outstanding": 0, "failed": 1})

    result = run_cli(monkeypatch, handler, ["hooks", "runs", "list"])
    assert result.exit_code == 0, result.output
    shown = visible(result.output)
    assert "r1" in shown
    assert "acted" in shown
    assert "Next page" not in shown


def test_hook_runs_list_names_the_flag_that_reads_the_next_page(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"items": [_RUN], "next_cursor": "ZmFpbGVk", "outstanding": 0, "failed": 2})

    result = run_cli(monkeypatch, handler, ["hooks", "runs", "list"])
    assert result.exit_code == 0, result.output
    assert visible(result.output).rstrip().endswith("Next page: --cursor ZmFpbGVk")


def test_hook_runs_retry_posts_to_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/hook-runs/r1/retry"
        return data_response({**_RUN, "status": "running", "attempts": 2})

    result = run_cli(monkeypatch, handler, ["hooks", "runs", "retry", "r1"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "running"


def test_hook_runs_retry_surfaces_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("hook run r1: its hook resumed ['i1']; discard this run once handled.", 409)

    result = run_cli(monkeypatch, handler, ["hooks", "runs", "retry", "r1"])
    assert result.exit_code != 0
    assert "its hook resumed" in visible(result.output)


def test_hook_runs_discard_needs_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without --yes")

    result = run_cli(monkeypatch, handler, ["hooks", "runs", "discard", "r1"])
    assert result.exit_code != 0
    assert "pass --yes to discard a hook run" in visible(result.output)


def test_hook_runs_discard_deletes_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/hook-runs/r1"
        return data_response({"discarded": "r1"})

    result = run_cli(monkeypatch, handler, ["hooks", "runs", "discard", "r1", "--yes"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"discarded": "r1"}
