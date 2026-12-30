"""``tai connectors`` exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from .remote_harness import Handler, data_response, error_response, field_table, run_cli, table_cell, visible

_SECRET = "s3cret-value"
_URLS = ["https://tai.example.com/callback", "https://alt.example.com/callback"]


def _field(name: str, kind: str, **marks: Any) -> dict[str, Any]:
    return {
        "field": name,
        "label": name,
        "kind": kind,
        "language": None,
        "required": False,
        "help": "",
        "example": None,
        "ends_connections": False,
        "starts": False,
        **marks,
    }


def _type(type_id: str, *definition: dict[str, Any], **facts: Any) -> dict[str, Any]:
    return {
        "id": type_id,
        "label": f"The {type_id} type",
        "description": "",
        "launch": "http",
        "session": "connection",
        "runs_as": "none",
        "lines": {"about": None, "connect": None},
        "listing": "connect",
        "definition": list(definition),
        "credential": {"kinds": ["none", "oauth", "form"], "field_name": "^.*$", "prefix": True},
        "unavailable_reason": None,
        **facts,
    }


_TYPES = [
    _type(
        "by-url",
        _field("url", "url", required=True, ends_connections=True),
        _field("headers", "pairs"),
        description="A server at an address.",
    ),
    _type(
        "by-code",
        _field("code", "code", language="python", required=True, starts=True),
        _field("packages", "lines", starts=True),
        _field("note", "text"),
        _field("accounts", "connectors"),
        _field("values", "variables"),
        launch="sandbox",
        listing="write",
        credential={"kinds": ["none"], "field_name": None, "prefix": False},
        unavailable_reason="No sandbox here.",
    ),
]
_NOTES: dict[str, Any] = {
    "id": "notes_0a1b2c3d",
    "name": "notes",
    "display_name": "Notes",
    "description": "",
    "category": "other",
    "source": {"kind": "custom", "type": "by-url", "owner": "alice", "mine": True},
    "cardinality": "many",
    "noun": {"one": "account", "many": "accounts"},
    "ways": [{"id": "signin", "label": "Sign in", "kind": "oauth"}],
    "client_credentials": "not set",
    "others_connected": 0,
}
_BOARD: dict[str, Any] = {
    **_NOTES,
    "id": "board",
    "name": "board",
    "display_name": "Board",
    "category": "work",
    "source": {"kind": "marketplace", "item": "board", "plugin": "acme-board"},
    "others_connected": None,
}
_LEDGER: dict[str, Any] = {**_BOARD, "id": "ledger_4d5e6f70", "name": "ledger", "display_name": "Ledger"}
_DETAIL: dict[str, Any] = {
    **_NOTES,
    "tools": [],
    "definition": {"url": "https://mcp.example.com", "headers": {"X-Org": "acme", "X-Team": "red"}},
    "credential": {
        "kind": "form",
        "fields": [{"name": "X-Key", "label": "Key", "secret": True, "required": True, "prefix": ""}],
    },
    "lines": {"about": None, "connect": None},
}
_CODE_DETAIL: dict[str, Any] = {
    **_DETAIL,
    "source": {**_NOTES["source"], "type": "by-code"},
    "definition": {
        "code": "old",
        "packages": ["a"],
        "accounts": [{"id": "board", "display_name": "Board", "owner_display_name": "Alice"}],
        "values": [{"name": "region", "secret": False, "owner_display_name": "Alice"}],
    },
    "credential": {"kind": "none"},
}
_DIRECTORY = {"connectors": [_NOTES, _BOARD], "categories": [], "types": _TYPES, "redirect_uris": _URLS}


def _connection(owner: str = "alice", state: str = "connected", connector_id: str = "notes_0a1b2c3d") -> dict[str, Any]:
    values = {} if owner == "alice" else None
    return {"connector_id": connector_id, "owner": owner, "state": state, "values": values}


class _Server:
    """Answers the connectors' routes, and keeps every write it was sent.

    ``refusal`` is its answer to a read of the connector ``nobody_s``.
    """

    def __init__(
        self,
        detail: dict[str, Any] = _DETAIL,
        *,
        connections: list[dict[str, Any]] | None = None,
        revoked: int = 0,
        refusal: httpx.Response | None = None,
    ) -> None:
        self.detail = detail
        self.connections = connections or []
        self.revoked = revoked
        self.refusal = refusal
        self.reads: list[str] = []
        self.writes: list[tuple[str, str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        if request.method == "GET":
            self.reads.append(path)
            if path == "/api/connectors":
                return data_response(_DIRECTORY)
            if path == "/api/connections":
                return data_response({"items": self.connections, "total": len(self.connections), "unhealthy": 0})
            connector = path.removeprefix("/api/connectors/")
            if connector == "nobody_s" and self.refusal is not None:
                return self.refusal
            named = {written: each for each in (_BOARD, _LEDGER) for written in (each["id"], each["name"])}
            return data_response(named.get(connector, self.detail))
        self.writes.append((request.method, path, json.loads(request.content) if request.content else None))
        if request.method == "PUT":
            return data_response({"connector": _NOTES, "revoked_connections": self.revoked})
        if request.method == "DELETE":
            return data_response({"revoked_connections": self.revoked})
        if path == "/api/connectors/discover":
            return data_response({"sign_in": None, "name_hint": "Notes"})
        return data_response(_NOTES, 201)

    @property
    def body(self) -> Any:
        ((_method, _path, body),) = self.writes
        return body


def _add(*options: str) -> list[str]:
    return ["connectors", "add", "notes", "--type", "by-url", "--display-name", "Notes", *options]


# --- list, get, types, discover --------------------------------------------


def test_list_prints_a_row_per_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _Server(), ["connectors", "list"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "id") == "notes_0a1b2c3d"
    assert table_cell(result.output, "source") == "custom"
    assert table_cell(result.output, "ways") == "signin"
    assert len(result.output.splitlines()) == 4


@pytest.mark.parametrize(
    ("options", "ids"),
    [
        ([], ["notes_0a1b2c3d", "board"]),
        (["--custom"], ["notes_0a1b2c3d"]),
        (["--category", "work"], ["board"]),
        (["--custom", "--category", "work"], []),
    ],
)
def test_list_narrows_and_json_keeps_each_view(
    monkeypatch: pytest.MonkeyPatch, options: list[str], ids: list[str]
) -> None:
    result = run_cli(monkeypatch, _Server(), ["connectors", "list", *options, "--json"])
    assert result.exit_code == 0, result.output
    views = {"notes_0a1b2c3d": _NOTES, "board": _BOARD}
    assert json.loads(result.output) == {**_DIRECTORY, "connectors": [views[each] for each in ids]}


def test_get_prints_the_connector_and_the_redirect_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, ["connectors", "get", "a/b"])
    assert result.exit_code == 0, result.output
    assert server.reads == ["/api/connectors/a%2Fb", "/api/connectors"]
    assert field_table(result.output)["display_name"] == "Notes"
    assert result.output.endswith("\n".join(["Redirect URLs", *_URLS]) + "\n")


def test_get_under_json_prints_the_answer_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, ["connectors", "get", "notes", "--json"])
    assert json.loads(result.output) == _DETAIL
    assert server.reads == ["/api/connectors/notes"]


def test_types_names_the_fields_of_each(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _Server(), ["connectors", "types"])
    assert result.exit_code == 0, result.output
    assert table_cell(result.output, "label") == "The by-url type"
    assert table_cell(result.output, "description") == "A server at an address."
    assert table_cell(result.output, "fields") == "url (url, required), headers (pairs)"
    assert table_cell(result.output, "credential") == "none, oauth, form"
    assert "No sandbox here." in result.output
    result = run_cli(monkeypatch, _Server(), ["connectors", "types", "--json"])
    assert json.loads(result.output) == _TYPES


def test_discover_posts_the_url_and_prints_the_redirect_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, ["connectors", "discover", "https://mcp.example.com"])
    assert result.exit_code == 0, result.output
    assert server.writes == [("POST", "/api/connectors/discover", {"url": "https://mcp.example.com"})]
    assert field_table(result.output)["name_hint"] == "Notes"
    assert all(url in result.output for url in _URLS)
    result = run_cli(monkeypatch, _Server(), ["connectors", "discover", "https://mcp.example.com", "--json"])
    assert json.loads(result.output) == {"sign_in": None, "name_hint": "Notes"}


# --- add -------------------------------------------------------------------


def test_add_sends_what_is_named_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, _add("--set", "url=https://mcp.example.com/?a=b", "--no-credential"))
    assert result.exit_code == 0, result.output
    assert server.writes == [
        (
            "POST",
            "/api/connectors",
            {
                "name": "notes",
                "display_name": "Notes",
                "type": "by-url",
                "definition": {"url": "https://mcp.example.com/?a=b"},
                "credential": {"kind": "none"},
            },
        )
    ]
    assert field_table(result.output)["id"] == "notes_0a1b2c3d"
    assert "Redirect URLs" not in result.output
    assert "Starting" not in result.output


def test_add_sends_every_option(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    options = ["--description", "Team notes", "--category", "work", "--profile", "small", "--runs-as", "key-1"]
    options += ["--set", "headers.X-Org=acme", "--set", "headers.X-Team=red=blue"]
    options += ["--field", "name=Authorization,label=Token,prefix=Bearer ", "--field", "name=X-Org,secret=false"]
    options += ["--session-ttl", "3600", "--with", "bob", "--with", "carol"]
    result = run_cli(monkeypatch, server, _add(*options))
    assert result.exit_code == 0, result.output
    assert server.body == {
        "name": "notes",
        "display_name": "Notes",
        "description": "Team notes",
        "category": "work",
        "type": "by-url",
        "sandbox_profile": "small",
        "runs_as": "key-1",
        "session_ttl_seconds": 3600,
        "definition": {"headers": {"X-Org": "acme", "X-Team": "red=blue"}},
        "credential": {
            "kind": "form",
            "fields": [
                {"name": "Authorization", "label": "Token", "secret": True, "required": True, "prefix": "Bearer "},
                {"name": "X-Org", "label": "X-Org", "secret": False, "required": True},
            ],
        },
        "with": ["bob", "carol"],
    }


def test_add_oauth_reads_the_client_secret_and_prints_the_redirect_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    options = ["--oauth", "--client-id", "app", "--client-secret-file", "-", "--auth-method", "client_secret_basic"]
    result = run_cli(monkeypatch, server, _add(*options), stdin=f"{_SECRET}\n")
    assert result.exit_code == 0, result.output
    assert server.body["credential"] == {
        "kind": "oauth",
        "client": {
            "client_id": "app",
            "client_secret": _SECRET,
            "token_endpoint_auth_method": "client_secret_basic",
        },
    }
    assert _SECRET not in result.output
    assert result.output.endswith("\n".join(["Redirect URLs", *_URLS]) + "\n")


def test_add_oauth_without_a_client_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, _add("--oauth", "--json"))
    assert server.body["credential"] == {"kind": "oauth"}
    assert json.loads(result.output) == _NOTES


def test_add_reads_each_field_by_its_kind_and_says_the_server_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "server.py"
    source.write_text("a = 1\n")
    server = _Server()
    args = ["connectors", "add", "notes", "--type", "by-code", "--display-name", "Notes", "--no-credential"]
    args += ["--set", f"code=@{source}", "--set", "packages=b", "--set", "packages=a", "--set", "note=@home"]
    args += ["--set", "accounts=board", "--set", "values=region"]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert server.body["definition"] == {
        "code": "a = 1\n",
        "packages": ["b", "a"],
        "note": "@home",
        "accounts": ["board"],
        "values": ["region"],
    }
    assert result.stderr == "Starting Notes…\n"


_ADD_BY_CODE = ["connectors", "add", "notes", "--type", "by-code", "--display-name", "Notes", "--no-credential"]


@pytest.mark.parametrize("command", [_ADD_BY_CODE, ["connectors", "edit", "notes"]])
def test_a_connector_a_field_names_is_sent_as_its_id(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    server = _Server(_CODE_DETAIL)
    args = [*command, "--set", "accounts=ledger", "--set", "accounts=board", "--set", "accounts=ledger_4d5e6f70"]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert server.body["definition"]["accounts"] == ["ledger_4d5e6f70", "board", "ledger_4d5e6f70"]


@pytest.mark.parametrize("command", [_ADD_BY_CODE, ["connectors", "edit", "notes"]])
@pytest.mark.parametrize(("text", "status"), [("no connector nobody_s", 404), ("nobody_s is disabled", 409)])
def test_a_connector_a_field_names_is_refused_as_an_argument_is(
    monkeypatch: pytest.MonkeyPatch, command: list[str], text: str, status: int
) -> None:
    server = _Server(_CODE_DETAIL, refusal=error_response(text, status))
    refused = run_cli(monkeypatch, server, [*command, "--set", "accounts=nobody_s"])
    as_argument = run_cli(monkeypatch, server, ["connectors", "get", "nobody_s"])
    assert text in visible(refused.output)
    assert (refused.exit_code, refused.output) == (as_argument.exit_code, as_argument.output)
    assert server.writes == []


@pytest.mark.parametrize(("value", "stdin", "code"), [("a = 1", None, "a = 1"), ("@-", "b = 2\n", "b = 2\n")])
def test_code_is_given_whole_or_on_stdin(
    monkeypatch: pytest.MonkeyPatch, value: str, stdin: str | None, code: str
) -> None:
    server = _Server()
    args = ["connectors", "add", "notes", "--type", "by-code", "--display-name", "Notes", "--no-credential"]
    result = run_cli(monkeypatch, server, [*args, "--set", f"code={value}"], stdin=stdin)
    assert result.exit_code == 0, result.output
    assert server.body["definition"] == {"code": code}


@pytest.mark.parametrize(
    ("options", "text"),
    [
        ([], "pass one of --no-credential, --oauth or --field"),
        (["--no-credential", "--oauth"], "pass only one of --no-credential, --oauth and --field"),
        (["--no-credential", "--client-id", "app"], "--client-id is given with --oauth alone"),
        (["--oauth", "--auth-method", "none"], "--client-secret-file and --auth-method need --client-id"),
        (["--oauth", "--client-id", "app", "--client-secret-file", "-"], "the client secret is empty"),
        (["--field", "label=Key"], "a field needs a name"),
        (["--field", "name=X-Key,secrt=false"], "secrt is not one of name, label, secret, required, prefix"),
        (["--field", "name=X-Key,secret=no"], "secret is true or false, got 'no'"),
        (["--field", "name=X-Key,name=X-Org"], "'name' was given more than once"),
        (["--no-credential", "--set", "path=/"], "path is not a field of type by-url: url, headers"),
        (["--no-credential", "--set", "url.a=b"], "url is not a field of pairs"),
        (["--no-credential", "--set", "headers=b"], "expected headers.NAME=VALUE"),
        (["--no-credential", "--set", "url=a", "--set", "url=b"], "'url' was given more than once"),
        (["--no-credential", "--type", "other"], "type other is not a registered type: by-url, by-code"),
    ],
)
def test_add_refuses_what_it_cannot_read_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, options: list[str], text: str
) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, _add(*options), stdin="\n")
    assert result.exit_code == 2
    assert text in visible(result.output)
    assert server.writes == []


def test_stdin_is_read_for_one_value_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    args = ["connectors", "add", "notes", "--type", "by-code", "--display-name", "Notes", "--set", "code=@-"]
    args += ["--oauth", "--client-id", "app", "--client-secret-file", "-"]
    result = run_cli(monkeypatch, server, args, stdin=_SECRET)
    assert result.exit_code == 2
    assert "only one option may read from stdin" in visible(result.output)
    assert server.writes == []


# --- edit ------------------------------------------------------------------


def test_edit_sends_what_is_named_alone_and_asks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(connections=[_connection()])
    args = ["connectors", "edit", "notes", "--name", "memos", "--description", "", "--exclude-tools", "wipe"]
    args += ["--session-ttl", "3600"]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert server.writes == [
        (
            "PUT",
            "/api/connectors/notes_0a1b2c3d",
            {"name": "memos", "description": "", "session_ttl_seconds": 3600, "exclude_tools": ["wipe"]},
        )
    ]
    assert "/api/connections" not in server.reads
    assert result.output.endswith("Revoked 0 accounts of notes_0a1b2c3d.\n")


def test_edit_replaces_one_pair_and_removes_another(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(connections=[_connection()])
    args = ["connectors", "edit", "notes", "--set", "headers.X-Org=other", "--unset", "headers.X-Team"]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert server.body == {"definition": {"url": "https://mcp.example.com", "headers": {"X-Org": "other"}}}


def test_edit_unsets_a_field_and_the_options(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    args = ["connectors", "edit", "notes"]
    for name in ("headers", "profile", "runs-as", "session-ttl", "exclude-tools"):
        args += ["--unset", name]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert server.body == {
        "sandbox_profile": None,
        "runs_as": None,
        "session_ttl_seconds": None,
        "exclude_tools": [],
        "definition": {"url": "https://mcp.example.com"},
    }


@pytest.mark.parametrize(
    ("options", "text"),
    [
        (["--profile", "small", "--unset", "profile"], "pass either --profile or --unset profile, not both"),
        (["--unset", "headers.X-Other"], "the connector has no headers.X-Other"),
        (["--unset", "headers."], "expected headers.NAME, got 'headers.'"),
        (["--unset", "path"], "path is not a field of type by-url: url, headers"),
    ],
)
def test_edit_refuses_an_unset_it_cannot_make(monkeypatch: pytest.MonkeyPatch, options: list[str], text: str) -> None:
    server = _Server()
    result = run_cli(monkeypatch, server, ["connectors", "edit", "notes", *options])
    assert result.exit_code == 2
    assert text in visible(result.output)
    assert server.writes == []


@pytest.mark.parametrize(
    "options",
    [
        ["--set", "url=https://other.example.com"],
        ["--no-credential"],
        ["--oauth"],
        ["--field", "name=X-Key,label=Key,secret=false"],
    ],
)
@pytest.mark.parametrize(("answer", "exit_code"), [("y\n", 0), ("n\n", 1)])
def test_edit_that_ends_connections_says_how_many_and_asks(
    monkeypatch: pytest.MonkeyPatch, options: list[str], answer: str, exit_code: int
) -> None:
    connections = [
        _connection(),
        _connection(state="revoked"),
        _connection(owner="bob"),
        _connection(connector_id="board"),
    ]
    server = _Server({**_DETAIL, "others_connected": 2}, connections=connections, revoked=3)
    result = run_cli(monkeypatch, server, ["connectors", "edit", "notes", *options], stdin=answer)
    assert result.exit_code == exit_code, result.output
    assert "This revokes 3 accounts (2 of other people)\n" in result.stderr
    assert "Save Notes?" in result.stderr
    assert len(server.writes) == (1 if exit_code == 0 else 0)
    assert ("Revoked 3 accounts of notes_0a1b2c3d." in result.stdout) == (exit_code == 0)


def test_edit_with_yes_says_and_does_not_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(connections=[_connection()], revoked=1)
    result = run_cli(monkeypatch, server, ["connectors", "edit", "notes", "--no-credential", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert result.stderr == "This revokes 1 account\n"
    assert json.loads(result.stdout) == {"connector": _NOTES, "revoked_connections": 1}


@pytest.mark.parametrize(
    "options",
    [["--no-credential"], ["--set", "url=https://mcp.example.com"], ["--field", "name=X-Key,label=Key"]],
)
def test_edit_that_ends_nothing_does_not_ask(monkeypatch: pytest.MonkeyPatch, options: list[str]) -> None:
    connections = [] if options == ["--no-credential"] else [_connection()]
    server = _Server(connections=connections)
    result = run_cli(monkeypatch, server, ["connectors", "edit", "notes", *options])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert len(server.writes) == 1


def test_edit_replaces_the_client_of_a_sign_in_without_asking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text(f"{_SECRET}\n")
    detail = {**_DETAIL, "credential": {"kind": "oauth", "issuer": "https://auth.example.com"}}
    server = _Server(detail, connections=[_connection()])
    args = ["connectors", "edit", "notes", "--oauth", "--client-id", "app", "--client-secret-file", str(secret_file)]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert server.body == {
        "credential": {"kind": "oauth", "client": {"client_id": "app", "client_secret": _SECRET}},
    }
    assert result.stderr == ""
    assert all(url in result.stdout for url in _URLS)


def test_edit_of_a_field_that_starts_the_server_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(_CODE_DETAIL)
    args = ["connectors", "edit", "notes", "--set", "packages=b", "--display-name", "Memos"]
    result = run_cli(monkeypatch, server, args)
    assert result.exit_code == 0, result.output
    assert result.stderr == "Starting Memos…\n"
    assert server.body == {
        "display_name": "Memos",
        "definition": {"code": "old", "packages": ["b"], "accounts": ["board"], "values": ["region"]},
    }


def test_edit_of_another_field_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _Server(_CODE_DETAIL), ["connectors", "edit", "notes", "--set", "note=x"])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""


@pytest.mark.parametrize("source", [_BOARD["source"], {"kind": "custom", "owner_display_name": "Bob"}])
def test_edit_takes_a_connector_of_the_caller_s_alone(monkeypatch: pytest.MonkeyPatch, source: dict[str, Any]) -> None:
    server = _Server({**_DETAIL, "source": source})
    result = run_cli(monkeypatch, server, ["connectors", "edit", "notes", "--description", "x"])
    assert result.exit_code == 2
    assert "notes is not a custom connector of yours" in visible(result.output)
    assert server.writes == []


# --- remove, share, unshare ------------------------------------------------


@pytest.mark.parametrize(
    ("options", "answer", "sent"), [([], "y\n", True), ([], "n\n", False), (["--yes"], None, True)]
)
def test_remove_says_what_it_revokes_and_asks(
    monkeypatch: pytest.MonkeyPatch, options: list[str], answer: str | None, sent: bool
) -> None:
    server = _Server(connections=[_connection(), _connection()], revoked=2)
    result = run_cli(monkeypatch, server, ["connectors", "remove", "notes", *options], stdin=answer)
    assert result.exit_code == (0 if sent else 1), result.output
    assert result.stderr.startswith("This revokes 2 accounts\n")
    assert ("Remove Notes?" in result.stderr) == (not options)
    assert server.writes == ([("DELETE", "/api/connectors/notes_0a1b2c3d", None)] if sent else [])
    assert result.stdout.strip() == ("Revoked 2 accounts of notes_0a1b2c3d." if sent else "")


def test_remove_with_no_connection_asks_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server(connections=[_connection(state="revoked")])
    result = run_cli(monkeypatch, server, ["connectors", "remove", "notes", "--json"], stdin="y\n")
    assert result.exit_code == 0, result.output
    assert "This revokes" not in result.stderr
    assert "Remove Notes?" in result.stderr
    assert json.loads(result.stdout) == {"revoked_connections": 0}


def test_remove_of_a_connector_not_the_caller_s_prints_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(_BOARD) if request.method == "GET" else error_response("no connector board", 404)

    result = run_cli(monkeypatch, handler, ["connectors", "remove", "board", "--yes"])
    assert result.exit_code == 1
    assert "no connector board" in visible(result.output)


def test_share_and_unshare_post_to_the_connector_s_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    share = ["connectors", "share", "notes", "--with", "bob", "--with", "carol"]
    assert run_cli(monkeypatch, server, share).exit_code == 0
    assert run_cli(monkeypatch, server, ["connectors", "unshare", "notes"]).exit_code == 0
    assert server.writes == [
        ("POST", "/api/connectors/notes/share", {"with": ["bob", "carol"]}),
        ("POST", "/api/connectors/notes/unshare", None),
    ]


@pytest.mark.parametrize("command", [["share", "notes"], ["add", "notes"]])
def test_no_command_shares_with_everyone(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    result = run_cli(monkeypatch, _Server(), ["connectors", *command, "--everyone"])
    assert result.exit_code == 2
    assert "No such option" in visible(result.output)


# --- vendor-app ------------------------------------------------------------

_VENDOR = ["connectors", "vendor-app"]
_VENDOR_ROUTE = "/api/connectors/team_tools/vendor-app"
_VENDOR_VIEW = {
    "client_id": "app",
    "token_endpoint_auth_method": "client_secret_basic",
    "issuer": "https://auth.example.com",
    "secret_set": True,
}
_DISCOVERY = {
    "authorization_servers": ["https://auth.example.com"],
    "redirect_uris": _URLS,
    "client_set": False,
    "automatic_client": "none",
}


def _capture(seen: list[tuple[str, str, Any]], answer: dict[str, Any]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.raw_path.decode(), body))
        return data_response(answer)

    return handler


@pytest.mark.parametrize(
    ("verb", "method", "path", "answer"),
    [
        ("get", "GET", _VENDOR_ROUTE, _VENDOR_VIEW),
        ("remove", "DELETE", _VENDOR_ROUTE, _VENDOR_VIEW),
        ("discover", "GET", f"{_VENDOR_ROUTE}/discovery", _DISCOVERY),
    ],
)
def test_vendor_app_prints_the_answer(
    monkeypatch: pytest.MonkeyPatch, verb: str, method: str, path: str, answer: dict[str, Any]
) -> None:
    seen: list[tuple[str, str, Any]] = []
    result = run_cli(monkeypatch, _capture(seen, answer), [*_VENDOR, verb, "team_tools"])
    assert result.exit_code == 0, result.output
    assert seen == [(method, path, None)]
    assert set(field_table(result.output)) == set(answer)
    result = run_cli(monkeypatch, _capture(seen, answer), [*_VENDOR, verb, "team_tools", "--json"])
    assert json.loads(result.output) == answer


def test_vendor_app_set_reads_the_secret_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, Any]] = []
    options = ["--client-id", "app", "--client-secret-file", "-"]
    options += ["--auth-method", "client_secret_basic", "--issuer", "https://auth.example.com"]
    result = run_cli(
        monkeypatch, _capture(seen, _VENDOR_VIEW), [*_VENDOR, "set", "team_tools", *options], stdin=f"{_SECRET}\n"
    )
    assert result.exit_code == 0, result.output
    assert seen == [
        (
            "PUT",
            _VENDOR_ROUTE,
            {
                "client_id": "app",
                "client_secret": _SECRET,
                "token_endpoint_auth_method": "client_secret_basic",
                "issuer": "https://auth.example.com",
            },
        )
    ]
    assert _SECRET not in result.output


def test_vendor_app_set_without_a_secret_sends_the_client_id_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, Any]] = []
    result = run_cli(monkeypatch, _capture(seen, _VENDOR_VIEW), [*_VENDOR, "set", "team_tools", "--client-id", "app"])
    assert result.exit_code == 0, result.output
    assert seen == [("PUT", _VENDOR_ROUTE, {"client_id": "app"})]


@pytest.mark.parametrize(
    ("options", "text"),
    [
        (["--client-secret", _SECRET], "No such option"),
        (["--client-secret-file", "-"], "--client-secret-file: the client secret is empty"),
    ],
)
def test_vendor_app_set_refuses_a_secret_as_an_argument_or_empty(
    monkeypatch: pytest.MonkeyPatch, options: list[str], text: str
) -> None:
    seen: list[tuple[str, str, Any]] = []
    args = [*_VENDOR, "set", "team_tools", "--client-id", "app", *options]
    result = run_cli(monkeypatch, _capture(seen, _VENDOR_VIEW), args, stdin="\n")
    assert result.exit_code == 2
    assert text in visible(result.output)
    assert seen == []


@pytest.mark.parametrize("args", [["get"], ["set", "--client-id", "app"], ["remove"], ["discover"]])
def test_a_vendor_app_refusal_prints_the_server_s_text(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    refusal = "connector team_tools has no oauth way"
    verb, *options = args
    result = run_cli(
        monkeypatch, lambda _request: error_response(refusal, 400), [*_VENDOR, verb, "team_tools", *options]
    )
    assert result.exit_code == 1
    assert refusal in visible(result.output)


# --- help ------------------------------------------------------------------


@pytest.mark.parametrize("verb", ["add", "edit"])
def test_the_help_of_a_save_says_how_to_wait_longer(monkeypatch: pytest.MonkeyPatch, verb: str) -> None:
    result = run_cli(monkeypatch, _Server(), ["connectors", verb, "--help"])
    assert result.exit_code == 0, result.output
    assert (
        "A save that starts a server may take minutes; for a longer wait run tai --timeout 600 connectors <command> ..."
    ) in visible(result.output)
