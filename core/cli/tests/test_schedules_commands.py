"""``tai schedules`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, run_cli, table_cell


def test_schedules_list_501_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("no installed backend exposes scheduling tools", 501)

    result = run_cli(monkeypatch, handler, ["schedules", "list"])
    assert result.exit_code != 0
    assert "scheduling tools" in result.output


_ROW = {
    "name": "nightly",
    "target_kind": "tool",
    "target_name": "report",
    "cadence": {"kind": "interval", "every": 60.0, "relative": False},
    "paused": False,
    "next_run_at_ts": 1783501200.0,
    "next_run_at_iso": "2026-07-08T09:00:00+00:00",
    "error": None,
}

_SESSION_ROW = {**_ROW, "name": "digest", "target_kind": "session", "target_name": "sess-7"}


def test_schedules_list_renders_the_typed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/schedules"
        return data_response([_ROW])

    result = run_cli(monkeypatch, handler, ["schedules", "list"])
    assert result.exit_code == 0, result.output
    header = result.output.splitlines()[0].split()
    assert header[:5] == ["name", "target_kind", "target_name", "cadence", "paused"]
    assert "nightly" in result.output
    assert "report" in result.output
    assert "2026-07-08T09:00:00+00:00" in result.output


def test_schedules_list_shows_a_session_targeted_schedules_kind_and_session(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response([_SESSION_ROW])

    result = run_cli(monkeypatch, handler, ["schedules", "list"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "target_kind") == "session"
    assert table_cell(result.output, "target_name") == "sess-7"


def test_schedules_server_datetime(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/schedules/server-datetime"
        return data_response({"now": "2026-07-08T00:00:00Z"})

    result = run_cli(monkeypatch, handler, ["schedules", "server-datetime"])
    assert result.exit_code == 0, result.output
    assert "2026-07-08" in result.output


def _capture(bodies: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/schedules"
        bodies.append(json.loads(request.content))
        return data_response({"scheduled": "report"})

    return handler


def test_schedules_add_sends_the_base_tool_and_a_cron_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(
        monkeypatch,
        _capture(bodies),
        ["schedules", "add", "report", "--tool-kw", "n=5", "--cron", "0 9 * * *", "--schedule-name", "morning"],
    )
    assert result.exit_code == 0, result.output
    assert bodies == [
        {
            "target_kind": "tool",
            "target_name": "report",
            "tool_kwargs": {"n": 5},
            "retry": "never_reached",
            "cadence": {
                "kind": "crontab",
                "minute": "0",
                "hour": "9",
                "day_of_month": "*",
                "month_of_year": "*",
                "day_of_week": "*",
            },
            "schedule_name": "morning",
        }
    ]


def test_schedules_add_refuses_a_six_field_cron(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", "--cron", "30 0 9 * * 1"])
    assert result.exit_code != 0
    assert "a crontab expression has 5 fields, got 6" in " ".join(result.output.split())
    assert bodies == []


def test_schedules_add_sends_an_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", "--every", "90"])
    assert result.exit_code == 0, result.output
    assert bodies[0]["cadence"] == {"kind": "interval", "every": 90.0, "relative": False}


def test_schedules_add_sends_a_json_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(
        monkeypatch,
        _capture(bodies),
        ["schedules", "add", "report", "--cadence", '{"kind": "interval", "every": 5, "relative": true}'],
    )
    assert result.exit_code == 0, result.output
    assert bodies[0]["cadence"] == {"kind": "interval", "every": 5.0, "relative": True}


def test_schedules_add_without_a_cadence_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report"])
    assert result.exit_code == 0, result.output
    assert bodies == [{"target_kind": "tool", "target_name": "report", "tool_kwargs": {}, "retry": "never_reached"}]


def test_schedules_add_sends_the_retry_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", "--retry", "not_known"])
    assert result.exit_code == 0, result.output
    assert bodies[0]["retry"] == "not_known"


@pytest.mark.parametrize("kind", ["agent", "session"])
def test_schedules_add_names_a_target_of_its_kind_with_its_input(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    bodies: list[dict] = []
    result = run_cli(
        monkeypatch,
        _capture(bodies),
        ["schedules", "add", "relay", "--target-kind", kind, "--input", '{"text": "daily summary"}', "--every", "60"],
    )
    assert result.exit_code == 0, result.output
    assert bodies == [
        {
            "target_kind": kind,
            "target_name": "relay",
            "tool_kwargs": {},
            "retry": "never_reached",
            "input": {"text": "daily summary", "attachments": []},
            "cadence": {"kind": "interval", "every": 60.0, "relative": False},
        }
    ]


def test_schedules_add_target_kind_defaults_to_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", "--tool-kw", "n=5"])
    assert result.exit_code == 0, result.output
    assert bodies[0]["target_kind"] == "tool"
    assert "input" not in bodies[0]


def test_schedules_add_refuses_an_unknown_target_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "relay", "--target-kind", "person"])
    assert result.exit_code != 0
    assert "--target-kind" in result.output
    assert bodies == []


@pytest.mark.parametrize(
    ("options", "refusal"),
    [
        (["--input", '{"text": "hi"}'], "targets a tool; input can only be a session's"),
        (["--target-kind", "agent"], "targets an agent; it needs an input"),
        (["--target-kind", "session", "--input", '{"text": "hi"}', "--tool-kw", "n=5"], "tool_kwargs can only shape"),
    ],
)
def test_schedules_add_refuses_a_member_of_another_kind_of_target(
    monkeypatch: pytest.MonkeyPatch, options: list[str], refusal: str
) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "relay", *options])
    assert result.exit_code != 0
    assert refusal in " ".join(result.output.split())
    assert bodies == []


def test_schedules_add_refuses_an_input_that_is_not_a_json_object(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(
        monkeypatch, _capture(bodies), ["schedules", "add", "relay", "--target-kind", "agent", "--input", "[1]"]
    )
    assert result.exit_code != 0
    assert "--input" in result.output
    assert bodies == []


@pytest.mark.parametrize(
    "options",
    [
        ["--every", "5", "--cron", "* * * * *"],
        ["--cron", "* * * * *", "--cadence", '{"kind": "interval", "every": 5}'],
        ["--every", "5", "--cadence", '{"kind": "interval", "every": 5}'],
    ],
)
def test_schedules_add_cadence_options_are_mutually_exclusive(
    monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", *options])
    assert result.exit_code != 0
    assert "at most one cadence option" in result.output
    assert bodies == []


@pytest.mark.parametrize(
    "options",
    [
        ["--cron", "* * * *"],
        ["--every", "0"],
        ["--schedule-name", "orphan"],
        ["--cadence", '{"kind": "solar"}'],
    ],
)
def test_schedules_add_an_invalid_body_is_a_bad_parameter(monkeypatch: pytest.MonkeyPatch, options: list[str]) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", *options])
    assert result.exit_code != 0
    assert "Invalid value" in result.output
    assert bodies == []


_BINDING = {"states": [{"state": "status", "subject_expr": {"content": ".x"}, "templates": ["t1"]}]}


def test_schedules_add_sends_the_door_contract_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["runs_as"] == "svc"
        assert body["start_expr"] == {"content": ".payload"}
        assert body["cancel_expr"] == {"content": "$parked[].id"}
        assert body["resume_expr"] == {"content": "$parked[0].id"}
        assert body["extras_expr"] == {"content": "{warm: .seed}"}
        assert body["state_binding"]["states"][0]["state"] == "status"
        assert body["state_binding"]["states"][0]["templates"] == ["t1"]
        return data_response({"name": "report"})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "schedules",
            "add",
            "report",
            "--every",
            "60",
            "--runs-as",
            "svc",
            "--start-expr",
            ".payload",
            "--cancel-expr",
            "$parked[].id",
            "--resume-expr",
            "$parked[0].id",
            "--extras-expr",
            "{warm: .seed}",
            "--state-binding",
            json.dumps(_BINDING),
        ],
    )
    assert result.exit_code == 0, result.output


def test_schedules_add_refuses_runs_as_without_a_cadence(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []
    result = run_cli(monkeypatch, _capture(bodies), ["schedules", "add", "report", "--runs-as", "svc"])
    assert result.exit_code != 0
    assert "runs_as needs a cadence; a run-once schedule runs as its caller" in result.output
    assert bodies == []


def test_schedules_add_sends_the_subject_door_field(monkeypatch: pytest.MonkeyPatch) -> None:
    subject = {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["subject"] == subject
        return data_response({"name": "report"})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "schedules",
            "add",
            "report",
            "--subject",
            '{"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}',
        ],
    )
    assert result.exit_code == 0, result.output


def test_schedules_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/schedules/report"
        return data_response({"deleted": True})

    result = run_cli(monkeypatch, handler, ["schedules", "delete", "report"])
    assert result.exit_code == 0, result.output


def _capture_schedule_add(seen: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/schedules"
        seen.update(json.loads(request.content))
        return data_response({"name": "s1"})

    return handler


def test_schedules_add_reads_tool_kwargs_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    kwargs_file = tmp_path / "tk.json"
    kwargs_file.write_text('{"token":"secret"}')
    seen: dict = {}
    result = run_cli(
        monkeypatch, _capture_schedule_add(seen), ["schedules", "add", "t", "--tool-kwargs-file", str(kwargs_file)]
    )
    assert result.exit_code == 0, result.output
    assert seen["tool_kwargs"] == {"token": "secret"}


def test_schedules_add_sends_inline_tool_kwargs_with_its_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_schedule_add(seen),
        ["schedules", "add", "t", "--tool-kwargs", '{"a":1,"b":"x"}', "--tool-kw", "a=2", "--tool-kw", "c=now"],
    )
    assert result.exit_code == 0, result.output
    assert (seen["target_kind"], seen["target_name"]) == ("tool", "t")
    assert seen["tool_kwargs"] == {"a": 2, "b": "x", "c": "now"}


def test_schedules_add_reads_tool_kwargs_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_schedule_add(seen),
        ["schedules", "add", "t", "--tool-kwargs-file", "-"],
        stdin='{"token":"secret"}',
    )
    assert result.exit_code == 0, result.output
    assert seen["tool_kwargs"] == {"token": "secret"}


def test_schedules_add_tool_kw_overrides_tool_kwargs_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    kwargs_file = tmp_path / "tk.json"
    kwargs_file.write_text('{"a":1,"token":"secret"}')
    seen: dict = {}
    result = run_cli(
        monkeypatch,
        _capture_schedule_add(seen),
        ["schedules", "add", "t", "--tool-kwargs-file", str(kwargs_file), "--tool-kw", "a=2"],
    )
    assert result.exit_code == 0, result.output
    assert seen["tool_kwargs"] == {"a": 2, "token": "secret"}


def test_schedules_add_rejects_both_tool_kwargs_and_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    kwargs_file = tmp_path / "tk.json"
    kwargs_file.write_text("{}")
    result = run_cli(
        monkeypatch,
        _capture_schedule_add({}),
        ["schedules", "add", "t", "--tool-kwargs", "{}", "--tool-kwargs-file", str(kwargs_file)],
    )
    assert result.exit_code != 0
    assert "--tool-kwargs-file" in result.output
