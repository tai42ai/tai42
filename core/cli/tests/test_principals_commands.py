"""``tai principals`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import inspect
import json
from typing import get_args

import httpx
import pytest
from click.testing import Result
from tai42_contract.access_control import AddedPrincipalKind

from tai42_cli.commands.principals import create_principal

from .remote_harness import data_response, error_response, run_cli, visible


def test_principals_list_renders_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/auth/principals"
        return data_response(
            [
                {
                    "user_id": "svc-1",
                    "kind": "service",
                    "display_name": "CI runner",
                    "created_by": "usr-owner",
                    "disabled": False,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "role": "release-bot",
                }
            ]
        )

    result = run_cli(monkeypatch, handler, ["principals", "list"])
    assert result.exit_code == 0, result.output
    assert "svc-1" in result.output
    assert "service" in result.output
    assert "disabled" in result.output
    assert "role" in result.output
    assert "release-bot" in result.output


@pytest.mark.parametrize(
    ("argv", "body"),
    [
        (["principals", "rename", "svc-1", "Release runner"], {"display_name": "Release runner"}),
        (["principals", "set-role", "svc-1", "viewer"], {"role": "viewer"}),
    ],
)
def test_principals_rename_and_set_role_send_their_one_field(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], body: dict[str, str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/auth/principals/svc-1"
        assert json.loads(request.content) == body
        return data_response({"user_id": "svc-1", "kind": "service"})

    result = run_cli(monkeypatch, handler, argv)
    assert result.exit_code == 0, result.output


def test_principals_create_sends_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/auth/principals"
        assert json.loads(request.content) == {
            "kind": "service",
            "display_name": "CI runner",
            "role": "editor",
            "user_id": "svc-1",
        }
        return data_response({"user_id": "svc-1", "kind": "service"})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "principals",
            "create",
            "--kind",
            "service",
            "--display-name",
            "CI runner",
            "--role",
            "editor",
            "--user",
            "svc-1",
        ],
    )
    assert result.exit_code == 0, result.output


def test_principals_create_omits_user_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "user_id" not in json.loads(request.content)
        return data_response({"user_id": "usr-minted", "kind": "human"})

    result = run_cli(
        monkeypatch,
        handler,
        ["principals", "create", "--kind", "human", "--display-name", "Alice", "--role", "editor"],
    )
    assert result.exit_code == 0, result.output


def test_principals_create_requires_kind_display_name_and_role(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        return data_response({})

    result = run_cli(monkeypatch, handler, ["principals", "create", "--display-name", "Alice", "--role", "editor"])
    assert result.exit_code != 0


def test_principals_create_rejects_unknown_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        return data_response({})

    result = run_cli(
        monkeypatch,
        handler,
        ["principals", "create", "--kind", "robot", "--display-name", "Alice", "--role", "editor"],
    )
    assert result.exit_code != 0


def test_principals_disable_sends_true(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/auth/principals/svc-1"
        assert json.loads(request.content) == {"disabled": True}
        return data_response({"user_id": "svc-1", "disabled": True})

    result = run_cli(monkeypatch, handler, ["principals", "disable", "svc-1"])
    assert result.exit_code == 0, result.output


def test_principals_disable_help_says_what_enabling_does_not_bring_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("help sends no request")

    result = run_cli(monkeypatch, handler, ["principals", "disable", "--help"])
    assert result.exit_code == 0, result.output
    text = visible(result.output)
    for said in (
        "Its sessions are ended and its private connections revoked.",
        "Its shared connections and team things pass to the administrator who disables it",
        "nothing passes where a person disables themselves.",
        "Enabling it again brings none of this back.",
    ):
        assert said in text


def test_principals_enable_sends_false(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/auth/principals/svc-1"
        assert json.loads(request.content) == {"disabled": False}
        return data_response({"user_id": "svc-1", "disabled": False})

    result = run_cli(monkeypatch, handler, ["principals", "enable", "svc-1"])
    assert result.exit_code == 0, result.output


_OWNS = [{"kind": "presets", "noun": "presets", "names": ["a", "b"]}]
_USED = [
    {
        "kind": "presets",
        "noun": "preset",
        "name": "a",
        "holders": [
            {"kind": "hook", "tag": "hooks", "name": "h", "locator": {}, "summary": "hook 'h' targets 'a'"},
            {"kind": "schedule", "tag": "s", "name": "s", "locator": {"count": 2}, "summary": "schedule: 2 withheld"},
        ],
    }
]
_ENDS = "Their sessions end; their keys and private connections go; their command sandbox and its disks go."


def _delete(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], *, owns: list, used: list, stdin: str | None = None
) -> tuple[Result, list[bytes]]:
    """``tai principals delete svc 1`` against an account owning ``owns``; the bodies its delete sent."""
    deletes: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        if request.method == "GET" and path == "/api/auth/principals":
            return data_response([{"user_id": "svc-0", "display_name": "O"}, {"user_id": "svc 1", "display_name": "R"}])
        if request.method == "GET":
            assert path == "/api/auth/principals/svc%201/end"
            return data_response({"owns": owns, "used_by_others": used})
        assert (request.method, path) == ("DELETE", "/api/auth/principals/svc%201")
        deletes.append(request.content)
        return data_response({"user_id": "svc 1", "deleted": True})

    result = run_cli(monkeypatch, handler, ["principals", "delete", "svc 1", *extra], json_output=True, stdin=stdin)
    return result, deletes


@pytest.mark.parametrize(
    ("owned", "said"),
    [
        ("keep", "Keep them as mine"),
        ("delete", "Delete them — Everything that uses them fails from now on."),
    ],
)
def test_principals_delete_prints_what_goes_and_sends_the_choice(
    monkeypatch: pytest.MonkeyPatch, owned: str, said: str
) -> None:
    result, deletes = _delete(monkeypatch, ["--owned", owned, "--yes"], owns=_OWNS, used=_USED)
    assert result.exit_code == 0, result.output
    assert result.stderr.splitlines() == [
        "Owns 2 presets",
        "Used by others:",
        "preset a — hook 'h' targets 'a'; schedule: 2 withheld",
        said,
        _ENDS,
    ]
    assert [json.loads(body) for body in deletes] == [{"owned": owned}]
    assert json.loads(result.stdout) == {"user_id": "svc 1", "deleted": True}


def test_principals_delete_names_a_used_thing_by_its_own_noun(monkeypatch: pytest.MonkeyPatch) -> None:
    holder = {"kind": "hook", "tag": "hooks", "name": "h", "locator": {}, "summary": "hook 'h' fires it"}
    links = {"kind": "trigger-links", "noun": "trigger links", "names": ["l"]}
    used = [
        {"kind": "trigger-links", "noun": "trigger link", "name": "l", "holders": [holder]},
        {"kind": "notes", "noun": "note", "name": "n", "holders": [holder]},
    ]
    result, _ = _delete(monkeypatch, ["--owned", "keep", "--yes"], owns=[links], used=used)
    assert result.exit_code == 0, result.output
    assert result.stderr.splitlines()[:4] == [
        "Owns 1 trigger links",
        "Used by others:",
        "trigger link l — hook 'h' fires it",
        "note n — hook 'h' fires it",
    ]


def test_principals_delete_of_one_owning_nothing_asks_no_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    result, deletes = _delete(monkeypatch, ["--yes"], owns=[], used=[])
    assert result.exit_code == 0, result.output
    assert result.stderr.splitlines() == ["Owns nothing.", "Nothing of theirs is used by others.", _ENDS]
    assert deletes == [b""]


def test_principals_delete_without_a_due_choice_is_refused_naming_the_option(monkeypatch: pytest.MonkeyPatch) -> None:
    result, deletes = _delete(monkeypatch, ["--yes"], owns=_OWNS, used=[])
    assert result.exit_code == 2
    assert "Owns 2 presets" in result.stderr
    assert "Invalid value for --owned: R owns things: choose to keep or delete them" in visible(result.stderr)
    assert deletes == []


@pytest.mark.parametrize(("stdin", "sent"), [("y\n", True), ("n\n", False), ("", False)])
def test_principals_delete_asks_unless_yes(monkeypatch: pytest.MonkeyPatch, stdin: str, sent: bool) -> None:
    result, deletes = _delete(monkeypatch, ["--owned", "keep"], owns=_OWNS, used=[], stdin=stdin)
    assert (result.exit_code == 0) is sent, result.output
    assert "Remove R?" in result.stderr
    assert len(deletes) == int(sent)


def test_principals_delete_of_an_unknown_id_stops_at_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "nothing is deleted"
        if request.url.path == "/api/auth/principals":
            return data_response([])
        return error_response("principal not found: 'gone'", 404)

    result = run_cli(monkeypatch, handler, ["principals", "delete", "gone", "--yes"])
    assert result.exit_code == 1
    assert "principal not found: 'gone'" in result.stderr


def test_principals_create_help_says_what_an_id_may_not_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("help sends no request")

    result = run_cli(monkeypatch, handler, ["principals", "create", "--help"])
    assert "not '.' or '..', with no backslash or control character" in visible(result.output)


def test_principals_create_kind_choices_are_the_kinds_the_contract_lets_an_administrator_add() -> None:
    kind = inspect.signature(create_principal, eval_str=True).parameters["kind"].annotation
    assert get_args(kind)[0] is AddedPrincipalKind
