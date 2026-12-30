"""The ``tai states`` remote command group, exercised against a fake
``/api/states*`` / ``/api/state-retention*`` server: every command shapes its request
to the door it @covers, the document commands read their body from ``--data`` /
``--file`` / stdin, the paging commands pass their optional query params, and typed
errors surface as a non-zero exit carrying the server message.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .ascii_locale import run_cli_under_ascii_locale
from .remote_harness import data_response, error_response, run_cli, visible

_RECORD_PATH = "/api/states/status/records/agent/relay/person/alice"


# -- declarations -------------------------------------------------------------


def test_list_gets_the_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states"
        assert request.headers["x-api-key"] == "test-key"
        return data_response([{"name": "status"}])

    result = run_cli(monkeypatch, handler, ["states", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [{"name": "status"}]


def test_list_prints_one_row_per_state(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"owner": "usr-1", "owner_display_name": "Alice", "enabled": True, "name": "status"},
        {"owner": "usr-2", "owner_display_name": "Bob", "enabled": False, "name": "alerts"},
    ]
    result = run_cli(monkeypatch, lambda _request: data_response(rows), ["states", "list"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.split()[:2] == ["owner", "owner_display_name"]
    assert [row.split() for row in printed] == [
        ["usr-1", "Alice", "true", "status"],
        ["usr-2", "Bob", "false", "alerts"],
    ]


def test_get_reads_one_state(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status"
        return data_response({"name": "status", "schema": {"type": "object"}})

    result = run_cli(monkeypatch, handler, ["states", "get", "status"])
    assert result.exit_code == 0, result.output
    assert "status" in result.output


def test_put_reads_the_declaration_data(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/states/status"
        assert json.loads(request.content) == {"declaration": {"schema": {"type": "object"}}}
        return data_response({"name": "status"})

    result = run_cli(monkeypatch, handler, ["states", "put", "status", "--data", '{"schema": {"type": "object"}}'])
    assert result.exit_code == 0, result.output


def test_put_reads_the_migration_program_from_its_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "rename.jq"
    program.write_text(".note = .text\n| del(.text)\n")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert json.loads(request.content) == {
            "declaration": {"schema": {"type": "object"}},
            "migration": {"program": ".note = .text\n| del(.text)\n"},
        }
        return data_response({"name": "status", "version": 4, "migrated": 2})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "put", "status", "--data", '{"schema": {"type": "object"}}', "--migration", str(program)],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["migrated"] == 2


def test_put_surfaces_a_failed_migration(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "bad.jq"
    program.write_text(".")

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("the migration of state 'status' failed on the record agent/relay person/alice", 409)

    result = run_cli(monkeypatch, handler, ["states", "put", "status", "--data", "{}", "--migration", str(program)])
    assert result.exit_code != 0
    assert "agent/relay person/alice" in visible(result.output)


def test_migrations_lists_the_history(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/migrations"
        return data_response([{"from_version": 3, "to_version": 4, "program": ".", "records": 2}])

    result = run_cli(monkeypatch, handler, ["states", "migrations", "status"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)[0]["records"] == 2


def test_migrations_prints_one_row_per_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"from_version": 3, "to_version": 4, "records": 2}, {"from_version": 1, "to_version": 2, "records": 7}]
    result = run_cli(monkeypatch, lambda _request: data_response(rows), ["states", "migrations", "status"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.split()[:2] == ["from_version", "to_version"]
    assert [row.split() for row in printed] == [["3", "4", "2"], ["1", "2", "7"]]


def test_put_rejects_both_data_and_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    doc = tmp_path / "decl.json"
    doc.write_text("{}")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when both sources are given")

    result = run_cli(monkeypatch, handler, ["states", "put", "status", "--data", "{}", "--file", str(doc)])
    assert result.exit_code != 0
    assert "only one of --data / --file" in visible(result.output)


def test_put_rejects_empty_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made when stdin is empty")

    result = run_cli(monkeypatch, handler, ["states", "put", "status"], stdin="  \n")
    assert result.exit_code != 0
    assert "no document on stdin" in visible(result.output)


def test_delete_hits_the_state_door(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/states/status"
        return data_response({"deleted": True})

    result = run_cli(monkeypatch, handler, ["states", "delete", "status"])
    assert result.exit_code == 0, result.output


def test_stats_reads_the_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/stats"
        return data_response({"total": 3, "by_kind": {"person": 3}})

    result = run_cli(monkeypatch, handler, ["states", "stats", "status"])
    assert result.exit_code == 0, result.output
    assert "total" in result.output


# -- attachments -------------------------------------------------------------------


def test_attachments_lists_the_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/attachments"
        return data_response([{"template": "counters", "path": "/c"}])

    result = run_cli(monkeypatch, handler, ["states", "attachments", "status"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [{"template": "counters", "path": "/c"}]


def test_attachments_prints_one_row_per_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"state": "status", "template": "counters", "path": ["c"], "parameters": {}, "declarations": {}},
        {"state": "status", "template": "labels", "path": [], "parameters": {}, "declarations": {}},
    ]
    result = run_cli(monkeypatch, lambda _request: data_response(rows), ["states", "attachments", "status"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.split()[:3] == ["state", "template", "path"]
    assert [row.split() for row in printed] == [
        ["status", "counters", '["c"]', "{}", "{}"],
        ["status", "labels", "[]", "{}", "{}"],
    ]


def test_get_attachment_reads_one_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/attachments/counters"
        return data_response({"template": "counters", "path": "/c", "parameters": {}, "declarations": {}})

    result = run_cli(monkeypatch, handler, ["states", "get-attachment", "status", "counters"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"template": "counters", "path": "/c", "parameters": {}, "declarations": {}}


def test_attachment_referees_prints_one_row_per_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/attachments/counters/referees"
        return data_response(
            {
                "action": "detach",
                "holders": [
                    {
                        "kind": "preset",
                        "name": "p",
                        "locator": {},
                        "summary": "preset 'p' binds template 'counters' on state 'status'",
                        "owned_kind": "presets",
                    }
                ],
            }
        )

    result = run_cli(monkeypatch, handler, ["states", "attachment-referees", "status", "counters"])
    assert result.exit_code == 0, result.output
    row, owned_kind = result.output.splitlines()[2].rsplit(None, 1)
    assert row.split(None, 3) == [
        "preset",
        "p",
        "{}",
        "preset 'p' binds template 'counters' on state 'status'",
    ]
    assert owned_kind == "presets"


def test_attachment_referees_json_prints_the_raw_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"action": "detach", "holders": []})

    result = run_cli(monkeypatch, handler, ["states", "attachment-referees", "status", "counters"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"action": "detach", "holders": []}


def test_attach_puts_the_body_from_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    body = tmp_path / "attach.json"
    body.write_text('{"path": "/c", "parameters": {}}')

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/states/status/attachments/counters"
        assert json.loads(request.content) == {"path": "/c", "parameters": {}}
        return data_response({"template": "counters"})

    result = run_cli(monkeypatch, handler, ["states", "attach", "status", "counters", "--file", str(body)])
    assert result.exit_code == 0, result.output


def test_attach_reads_the_migration_program_from_its_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "migration.jq"
    program.write_text(".count = 0")

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"path": ["counters"], "migration": {"program": ".count = 0"}}
        return data_response({"version": 2, "held": [], "migrated": 3})

    argv = ["states", "attach", "status", "counters", "--data", '{"path": ["counters"]}', "--migration", str(program)]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 0, result.output


def test_attach_refuses_a_migration_beside_a_body_that_is_no_object(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "migration.jq"
    program.write_text(".")

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing is sent")

    argv = ["states", "attach", "status", "counters", "--data", "[]", "--migration", str(program)]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 2


def test_check_attach_posts_the_attach_body_and_prints_the_verdict(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "seed.jq"
    program.write_text(".counters = {}")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/states/status/attachments/counters/check"
        assert json.loads(request.content) == {"path": ["c"], "migration": {"program": ".counters = {}"}}
        return data_response({"state": "status", "template": "counters", "admitted": True})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "check-attach", "status", "counters", "--data", '{"path": ["c"]}', "--migration", str(program)],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"state": "status", "template": "counters", "admitted": True}


def test_check_attach_reads_the_body_from_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    body = tmp_path / "attach.json"
    body.write_text('{"path": []}')

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"path": []}
        return data_response({"state": "status", "template": "counters", "admitted": True})

    result = run_cli(monkeypatch, handler, ["states", "check-attach", "status", "counters", "--file", str(body)])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("attach path 'c' overlaps template 'labels'", 422),
        ("state template counters cannot be attached on state status: 1 state(s) of others refuse it", 409),
    ],
)
def test_check_attach_surfaces_the_attachs_refusal(monkeypatch: pytest.MonkeyPatch, text: str, status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(text, status)

    result = run_cli(monkeypatch, handler, ["states", "check-attach", "status", "counters", "--data", "{}"])
    assert result.exit_code != 0
    assert text in visible(result.output)


def test_update_attachment_patches_the_declarations(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        assert request.url.path == "/api/states/status/attachments/counters"
        assert json.loads(request.content) == {"declarations": {"cap": 10}}
        return data_response({"template": "counters"})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "update-attachment", "status", "counters", "--declarations", '{"cap": 10}'],
    )
    assert result.exit_code == 0, result.output


def test_update_attachment_sends_options_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        assert request.url.path == "/api/states/status/attachments/counters"
        assert json.loads(request.content) == {"declarations": {"cap": 10}, "options": {"close": {}}}
        return data_response({"template": "counters"})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "update-attachment",
            "status",
            "counters",
            "--declarations",
            '{"cap": 10}',
            "--options",
            '{"close": {}}',
        ],
    )
    assert result.exit_code == 0, result.output


def test_detach_reads_the_migration_program_from_its_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    program = tmp_path / "migration.jq"
    program.write_text("del(.counters)")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert json.loads(request.content) == {"migration": {"program": "del(.counters)"}}
        return data_response({"version": 3, "migrated": 2})

    result = run_cli(monkeypatch, handler, ["states", "detach", "status", "counters", "--migration", str(program)])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("name", [".", ".."])
def test_detach_of_a_template_named_as_a_dot_segment_sends_nothing(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        return data_response({"version": 3, "migrated": None})

    result = run_cli(monkeypatch, handler, ["states", "detach", "status", name])
    assert sent == []
    assert result.exit_code == 2, result.output


def test_detach_deletes_the_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/states/status/attachments/counters"
        assert request.content == b""
        return data_response({"version": 3, "migrated": None})

    result = run_cli(monkeypatch, handler, ["states", "detach", "status", "counters"])
    assert result.exit_code == 0, result.output


# -- subjects + records -------------------------------------------------------


def test_subjects_pages_with_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/subjects"
        assert request.url.params["kind"] == "person"
        assert request.url.params["page_size"] == "2"
        assert request.url.params["cursor"] == "c1"
        return data_response({"items": [], "next_cursor": None})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "subjects", "status", "--kind", "person", "--page-size", "2", "--cursor", "c1"],
    )
    assert result.exit_code == 0, result.output


def test_a_subjects_page_with_more_after_it_ends_with_the_next_page_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"subjects": [], "next_cursor": "TOKEN123", "held": []})

    result = run_cli(monkeypatch, handler, ["states", "subjects", "status", "--page-size", "1"])
    assert result.exit_code == 0, result.output
    assert result.output.rstrip().endswith("Next page: --cursor TOKEN123")


_SUBJECT = {"target_kind": "agent", "target_name": "relay", "kind": "person", "key": "alice"}
_PAGE_COMMANDS = [
    (["states", "subjects", "status"], "subjects"),
    (["states", "search", "status", "--filters", '{"tier": "gold"}'], "matches"),
]


@pytest.mark.parametrize(("command", "items_key"), _PAGE_COMMANDS, ids=["subjects", "search"])
def test_a_page_of_subjects_prints_its_rows_then_the_held_saves(
    monkeypatch: pytest.MonkeyPatch, command: list[str], items_key: str
) -> None:
    page = {
        items_key: [{"subject": _SUBJECT, "updated_at": 12.5}],
        "next_cursor": None,
        "held": [
            {"save_id": "8", "held_by": "7", "subjects": [_SUBJECT]},
            {"save_id": "7", "held_by": "7", "subjects": []},
        ],
    }
    result = run_cli(monkeypatch, lambda _request: data_response(page), command)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].split() == ["subject", "updated_at"]
    assert lines[2].split() == [*json.dumps(_SUBJECT).split(), "12.5"]
    assert lines[3] == "Held saves:"
    assert lines[4].split() == ["save_id", "held_by", "subjects"]
    assert [line.rstrip().split(None, 2) for line in lines[6:]] == [
        ["8", "7", json.dumps([_SUBJECT])],
        ["7", "7", "[]"],
    ]


@pytest.mark.parametrize(("command", "items_key"), _PAGE_COMMANDS, ids=["subjects", "search"])
def test_a_page_of_subjects_with_no_held_save_prints_its_rows_alone(
    monkeypatch: pytest.MonkeyPatch, command: list[str], items_key: str
) -> None:
    page = {items_key: [{"subject": _SUBJECT, "updated_at": 12.5}], "next_cursor": None, "held": []}
    result = run_cli(monkeypatch, lambda _request: data_response(page), command)
    assert result.exit_code == 0, result.output
    assert len(result.output.splitlines()) == 3


@pytest.mark.parametrize(("command", "items_key"), _PAGE_COMMANDS, ids=["subjects", "search"])
def test_a_page_of_subjects_under_json_is_the_raw_page(
    monkeypatch: pytest.MonkeyPatch, command: list[str], items_key: str
) -> None:
    page = {items_key: [], "next_cursor": None, "held": [{"save_id": "7", "held_by": "7", "subjects": []}]}
    result = run_cli(monkeypatch, lambda _request: data_response(page), command, json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == page


def test_subjects_omits_absent_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert not request.url.params
        return data_response({"items": [], "next_cursor": None})

    result = run_cli(monkeypatch, handler, ["states", "subjects", "status"])
    assert result.exit_code == 0, result.output


def test_search_posts_filters_with_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/states/status/records/search"
        assert json.loads(request.content) == {"filters": {"tier": "gold"}, "page_size": 5, "cursor": "c2"}
        return data_response({"items": [], "next_cursor": None})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "search", "status", "--filters", '{"tier": "gold"}', "--page-size", "5", "--cursor", "c2"],
    )
    assert result.exit_code == 0, result.output


def test_search_omits_absent_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"filters": {}}
        return data_response({"items": []})

    result = run_cli(monkeypatch, handler, ["states", "search", "status", "--filters", "{}"])
    assert result.exit_code == 0, result.output


def test_validate_posts_the_candidate_document(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/states/status/records/validate"
        assert json.loads(request.content) == {"count": 1}
        return data_response({"fits": True, "reasons": []})

    result = run_cli(monkeypatch, handler, ["states", "validate", "status", "--data", '{"count": 1}'])
    assert result.exit_code == 0, result.output


def test_check_pages_with_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/records/check"
        assert request.url.params["kind"] == "person"
        assert request.url.params["page_size"] == "2"
        assert request.url.params["cursor"] == "c1"
        return data_response({"checked": 0, "items": [], "next_cursor": None, "held": []})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "check", "status", "--kind", "person", "--page-size", "2", "--cursor", "c1"],
    )
    assert result.exit_code == 0, result.output


def test_check_omits_absent_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/states/status/records/check"
        assert not request.url.params
        return data_response({"checked": 0, "items": [], "next_cursor": None, "held": []})

    result = run_cli(monkeypatch, handler, ["states", "check", "status"])
    assert result.exit_code == 0, result.output


def test_read_gets_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == _RECORD_PATH
        return data_response({"document": {"count": 1}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "read",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "count" in result.output


def test_replace_puts_the_whole_document(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    doc = tmp_path / "doc.json"
    doc.write_text('{"count": 2}')

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == _RECORD_PATH
        assert json.loads(request.content) == {"count": 2}
        return data_response({"document": {"count": 2}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "replace",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "--file",
            str(doc),
        ],
    )
    assert result.exit_code == 0, result.output


def test_merge_patches_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        assert request.url.path == _RECORD_PATH
        assert json.loads(request.content) == {"count": 3}
        return data_response({"document": {"count": 3}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "merge",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
        ],
        stdin='{"count": 3}',
    )
    assert result.exit_code == 0, result.output


def test_apply_wraps_a_bare_op_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"{_RECORD_PATH}/deltas"
        assert json.loads(request.content) == {"ops": [{"op": "inc", "path": "/count"}], "op_id": "b1"}
        return data_response({"document": {"count": 4}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "apply",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "--data",
            '[{"op": "inc", "path": "/count"}]',
            "--op-id",
            "b1",
        ],
    )
    assert result.exit_code == 0, result.output


def test_apply_honors_an_envelope_op_id(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"ops": [{"op": "inc"}], "op_id": "inner"}
        return data_response({"document": {}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "apply",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "--data",
            '{"ops": [{"op": "inc"}], "op_id": "inner"}',
            "--op-id",
            "outer",
        ],
    )
    assert result.exit_code == 0, result.output


def test_template_jq_eval_gets_the_result_with_json_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"{_RECORD_PATH}/template-jq/due_set"
        # Each --param travels as a query param carrying its JSON value verbatim.
        assert request.url.params.get("run") == '"r1"'
        return data_response({"name": "due_set", "purpose": "input", "value": [{"id": "a"}]})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "template-jq",
            "eval",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "due_set",
            "--param",
            'run="r1"',
        ],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"name": "due_set", "purpose": "input", "value": [{"id": "a"}]}


def test_template_jq_eval_rejects_a_malformed_param(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        return data_response({})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "template-jq",
            "eval",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "due_set",
            "--param",
            "bare",
        ],
    )
    assert result.exit_code != 0


def test_template_jq_apply_posts_input_and_op_id(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"{_RECORD_PATH}/template-jq/outcome"
        assert json.loads(request.content) == {"input": {"chip": "note"}, "op_id": "r1"}
        return data_response({"name": "outcome", "applied": True, "data": {"ledger": []}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "template-jq",
            "apply",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "outcome",
            "--input",
            '{"chip": "note"}',
            "--op-id",
            "r1",
        ],
    )
    assert result.exit_code == 0, result.output


def test_template_jq_apply_reads_input_from_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    body_file = tmp_path / "input.json"
    body_file.write_text('{"chip": "ask"}')

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{_RECORD_PATH}/template-jq/outcome"
        assert json.loads(request.content) == {"input": {"chip": "ask"}}
        return data_response({"name": "outcome", "applied": False, "data": None, "skipped": []})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "template-jq",
            "apply",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "outcome",
            "--input",
            f"@{body_file}",
        ],
    )
    assert result.exit_code == 0, result.output


def test_erase_deletes_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == _RECORD_PATH
        return data_response({"erased": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "erase",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
        ],
    )
    assert result.exit_code == 0, result.output


def test_fold_posts_into_and_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"{_RECORD_PATH}/fold"
        assert json.loads(request.content) == {
            "into": {"target_kind": "agent", "target_name": "relay", "kind": "person", "key": "bob"},
            "mode": "prefer-target",
        }
        return data_response({"folded": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "fold",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "--into",
            '{"target_kind": "agent", "target_name": "relay", "kind": "person", "key": "bob"}',
            "--mode",
            "prefer-target",
        ],
    )
    assert result.exit_code == 0, result.output


def test_writes_pages_with_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"{_RECORD_PATH}/writes"
        assert request.url.params["page_size"] == "2"
        assert request.url.params["cursor"] == "c3"
        return data_response({"items": [], "next_cursor": None})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "writes",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
            "--page-size",
            "2",
            "--cursor",
            "c3",
        ],
    )
    assert result.exit_code == 0, result.output


def test_writes_omits_absent_params(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert not request.url.params
        return data_response({"items": []})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "writes",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "person",
            "--key",
            "alice",
        ],
    )
    assert result.exit_code == 0, result.output


def test_writes_prints_one_row_per_write_then_the_next_page_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {
        "items": [{"seq": 2, "at": 9.5, "origin": "api", "paths": ["a"]}, {"seq": 1, "at": 8.5, "origin": "api"}],
        "next_cursor": "c4",
    }
    subject = ["--target-kind", "agent", "--target-name", "relay", "--kind", "person", "--key", "alice"]
    result = run_cli(monkeypatch, lambda _request: data_response(page), ["states", "writes", "status", *subject])
    assert result.exit_code == 0, result.output
    header, _separator, *printed, flag = result.output.splitlines()
    assert header.split() == ["seq", "at", "origin", "paths"]
    assert [row.split() for row in printed] == [["2", "9.5", "api", '["a"]'], ["1", "8.5", "api"]]
    assert flag == "Next page: --cursor c4"


def test_consumers_prints_one_row_per_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/states/status/consumers"
        return data_response(
            [
                {
                    "kind": "hook",
                    "tag": "hooks",
                    "name": "nightly",
                    "locator": {},
                    "summary": "hook 'nightly'",
                    "owned_kind": "hooks",
                },
                {
                    "kind": "schedule",
                    "tag": "schedules",
                    "name": "schedules",
                    "locator": {"count": 2},
                    "summary": "2 schedules",
                    "owned_kind": None,
                },
            ]
        )

    result = run_cli(monkeypatch, handler, ["states", "consumers", "status"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed = result.output.splitlines()
    assert header.split() == ["kind", "tag", "name", "locator", "summary", "owned_kind"]
    assert [row.split() for row in printed] == [
        ["hook", "hooks", "nightly", "{}", "hook", "'nightly'", "hooks"],
        ["schedule", "schedules", "schedules", '{"count":', "2}", "2", "schedules"],
    ]


def test_prune_posts_to_the_retention_door(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/state-retention/prune"
        assert request.content == b""
        return data_response({"pruned": 7})

    result = run_cli(monkeypatch, handler, ["states", "prune"])
    assert result.exit_code == 0, result.output
    assert "pruned" in result.output


# -- record key percent-encoding ----------------------------------------------

# A thread subject's key is the thread id ``bridge:{route}:{quote(principal)}/{id}`` — it
# carries ``/`` and ``:``, both of which must be percent-encoded into ONE path segment so
# the server routes the record door (raw-path matched) rather than splitting the key.
_SLASH_KEY = "bridge:relay:+15550001111/u-42"
_ENCODED_KEY = "bridge%3Arelay%3A%2B15550001111%2Fu-42"


def _read_slash_key_args(key: str) -> list[str]:
    return [
        "states",
        "read",
        "status",
        "--target-kind",
        "agent",
        "--target-name",
        "relay",
        "--kind",
        "thread",
        "--key",
        key,
    ]


def test_record_key_with_slash_is_one_encoded_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # The raw (wire) path keeps the key percent-encoded as a single segment; the
        # decoded path carries the ``/`` back inside the key.
        assert request.url.raw_path.decode() == f"/api/states/status/records/agent/relay/thread/{_ENCODED_KEY}"
        assert request.url.path == f"/api/states/status/records/agent/relay/thread/{_SLASH_KEY}"
        return data_response({"document": {"count": 1}})

    result = run_cli(monkeypatch, handler, _read_slash_key_args(_SLASH_KEY))
    assert result.exit_code == 0, result.output


def test_record_key_ending_in_writes_stays_one_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    # A key whose tail is a sub-action name must not read as ``…/{key}/writes``.
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.raw_path.decode() == "/api/states/status/records/agent/relay/thread/t%2Fwrites"
        return data_response({"document": None})

    result = run_cli(monkeypatch, handler, _read_slash_key_args("t/writes"))
    assert result.exit_code == 0, result.output


def test_record_writes_door_of_a_slashed_key_encodes_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.raw_path.decode() == (f"/api/states/status/records/agent/relay/thread/{_ENCODED_KEY}/writes")
        return data_response({"entries": [], "next_cursor": None})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "states",
            "writes",
            "status",
            "--target-kind",
            "agent",
            "--target-name",
            "relay",
            "--kind",
            "thread",
            "--key",
            _SLASH_KEY,
        ],
    )
    assert result.exit_code == 0, result.output


# -- error surfacing ----------------------------------------------------------


def test_get_surfaces_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("state 'status' not found", 404)

    result = run_cli(monkeypatch, handler, ["states", "get", "status"])
    assert result.exit_code != 0
    assert "not found" in visible(result.output)


# -- pending saves ------------------------------------------------------------


def test_pending_saves_list_passes_its_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/state-pending-saves"
        assert dict(request.url.params) == {"status": "failed", "page_size": "10", "cursor": "42"}
        return data_response({"items": [], "next_cursor": None, "outstanding": 1, "failed": 1})

    result = run_cli(
        monkeypatch,
        handler,
        ["states", "pending-saves", "list", "--status", "failed", "--page-size", "10", "--cursor", "42"],
        json_output=True,
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["failed"] == 1


def test_pending_saves_list_prints_one_row_per_save_then_the_next_page_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    page = {
        "items": [{"id": "9", "status": "failed"}, {"id": "8", "status": "parked"}],
        "next_cursor": "8",
        "outstanding": 2,
        "failed": 1,
    }
    result = run_cli(monkeypatch, lambda _request: data_response(page), ["states", "pending-saves", "list"])
    assert result.exit_code == 0, result.output
    header, _separator, *printed, flag = result.output.splitlines()
    assert header.split()[:2] == ["id", "status"]
    assert [row.split() for row in printed] == [["9", "failed"], ["8", "parked"]]
    assert flag == "Next page: --cursor 8"


def test_pending_saves_retry_posts_to_the_save(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/state-pending-saves/17/retry"
        return data_response({"id": "17", "status": "applied", "last_error": None})

    result = run_cli(monkeypatch, handler, ["states", "pending-saves", "retry", "17"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["status"] == "applied"


def test_pending_saves_discard_needs_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without --yes")

    result = run_cli(monkeypatch, handler, ["states", "pending-saves", "discard", "17"])
    assert result.exit_code != 0
    assert "pass --yes to discard a pending save" in visible(result.output)


def test_pending_saves_discard_deletes_the_save(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/state-pending-saves/17"
        return data_response({"discarded": "17"})

    result = run_cli(monkeypatch, handler, ["states", "pending-saves", "discard", "17", "--yes"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"discarded": "17"}


def test_pending_saves_retry_surfaces_the_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("pending save 17 is not failed", 409)

    result = run_cli(monkeypatch, handler, ["states", "pending-saves", "retry", "17"])
    assert result.exit_code != 0
    assert "pending save 17 is not failed" in visible(result.output)


_UTF8_DOCUMENT = '{"label": "caf\u00e9"}'.encode()


@pytest.mark.parametrize("source", ["--file", "stdin"])
def test_states_put_reads_its_document_as_utf8_whatever_the_locale(tmp_path, source: str) -> None:
    (tmp_path / "doc.json").write_bytes(_UTF8_DOCUMENT)
    file_args = ["--file", str(tmp_path / "doc.json")] if source == "--file" else []
    args = ["states", "put", "status", *file_args]

    exit_code, output, bodies = run_cli_under_ascii_locale(args, stdin=_UTF8_DOCUMENT)

    assert exit_code == 0, output
    assert bodies == [{"declaration": {"label": "caf\u00e9"}}]


def test_states_template_jq_apply_reads_an_input_file_as_utf8_whatever_the_locale(tmp_path) -> None:
    (tmp_path / "input.json").write_bytes(_UTF8_DOCUMENT)
    args = [
        "states",
        "template-jq",
        "apply",
        "status",
        "--target-kind",
        "agent",
        "--target-name",
        "relay",
        "--kind",
        "person",
        "--key",
        "alice",
        "outcome",
        "--input",
        f"@{tmp_path / 'input.json'}",
    ]

    exit_code, output, bodies = run_cli_under_ascii_locale(args)

    assert exit_code == 0, output
    assert [body["input"] for body in bodies] == [{"label": "caf\u00e9"}]


# -- files named on the command line ------------------------------------------

_RECORD_ARGS = ["--target-kind", "agent", "--target-name", "relay", "--kind", "person", "--key", "alice"]


@pytest.mark.parametrize(
    "argv",
    [
        ["put", "status", "--file"],
        ["put", "status", "--data", "{}", "--migration"],
        ["attach", "status", "counters", "--file"],
        ["attach", "status", "counters", "--data", "{}", "--migration"],
        ["detach", "status", "counters", "--migration"],
        ["validate", "status", "--file"],
        ["replace", "status", *_RECORD_ARGS, "--file"],
        ["merge", "status", *_RECORD_ARGS, "--file"],
        ["apply", "status", *_RECORD_ARGS, "--file"],
    ],
    ids=lambda argv: f"{argv[0]}{argv[-1]}",
)
@pytest.mark.parametrize("named", ["missing", "a-directory"])
def test_a_file_option_refuses_a_path_that_holds_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path, argv: list[str], named: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing is sent")

    path = tmp_path / "missing.json" if named == "missing" else tmp_path
    result = run_cli(monkeypatch, handler, ["states", *argv, str(path)])
    assert result.exit_code == 2
    assert f"Invalid value for {argv[-1]}: cannot read {str(path)!r}" in visible(result.output)


def test_template_jq_input_refuses_a_missing_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing is sent")

    argv = ["states", "template-jq", "apply", "status", "bump", *_RECORD_ARGS, "--input", f"@{tmp_path / 'missing'}"]
    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 2
    assert "Invalid value for --input" in visible(result.output)
