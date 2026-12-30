"""``tai auth`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest
from click.testing import Result

from .remote_harness import data_response, error_response, run_cli, visible


def test_auth_whoami_happy(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/auth/me"
        assert request.headers["x-api-key"] == "test-key"
        return data_response(
            {
                "user_id": "u1",
                "owner_user_id": None,
                "admin": False,
                "scopes": ["read"],
                "routes": [],
                "route_patterns": [],
                "sub_mcp": [],
                "tools": [],
                "mintable": True,
            }
        )

    result = run_cli(monkeypatch, handler, ["auth", "whoami"])
    assert result.exit_code == 0, result.output
    assert "u1" in result.output


def test_auth_whoami_renders_the_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/me"
        return data_response(
            {
                "user_id": "svc-1",
                "owner_user_id": None,
                "admin": False,
                "scopes": ["read"],
                "routes": [],
                "route_patterns": [],
                "principal": {"user_id": "svc-1", "kind": "service", "display_name": "CI runner"},
            }
        )

    result = run_cli(monkeypatch, handler, ["auth", "whoami"])
    assert result.exit_code == 0, result.output
    # The projection's principal mapping renders (its display name is visible in the table).
    assert "CI runner" in result.output


def test_auth_whoami_json_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"user_id": "u1", "admin": True, "scopes": ["*"]})

    result = run_cli(monkeypatch, handler, ["auth", "whoami"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["admin"] is True


def test_auth_whoami_error_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("Unauthorized", 401)

    result = run_cli(monkeypatch, handler, ["auth", "whoami"])
    assert result.exit_code != 0
    assert "Unauthorized" in result.output


def _methods_response(key: str) -> httpx.Response:
    return data_response({"methods": [], "needs_setup": False, "setup_login": None, "claim_fragment_key": key})


def test_auth_claim_sends_no_credential_and_extracts_token_from_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        # Both public calls carry NO credential header.
        assert "x-api-key" not in request.headers
        assert "authorization" not in request.headers
        if request.url.path == "/api/login/methods":
            return _methods_response("claim")
        # A full pasted claim URL is reduced to its fragment token.
        assert json.loads(request.content) == {"token": "clm-abc123"}
        return data_response({"token": "sk-live", "user_id": "u1"})

    result = run_cli(monkeypatch, handler, ["auth", "claim", "https://host/login#claim=clm-abc123"])
    assert result.exit_code == 0, result.output
    assert "sk-live" in result.output
    assert seen == ["GET /api/login/methods", "POST /api/login/claim"]


@pytest.mark.parametrize(
    ("link", "server"),
    [
        ("https://other.example/login#claim=clm-1", "https://other.example"),
        ("http://127.0.0.1:9000/login#claim=clm-1", "http://127.0.0.1:9000"),
        ("HTTPS://other.example/deep/login?next=/#claim=clm-1", "https://other.example"),
        ("/login#claim=clm-1", "http://testserver"),
        ("#claim=clm-1", "http://testserver"),
    ],
)
@pytest.mark.parametrize("from_stdin", [False, True])
def test_auth_claim_exchanges_a_link_at_the_server_it_names(
    monkeypatch: pytest.MonkeyPatch, link: str, server: str, from_stdin: bool
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/api/login/methods":
            return _methods_response("claim")
        assert json.loads(request.content) == {"token": "clm-1"}
        return data_response({"token": "sk-live", "user_id": "u1"})

    argv = ["auth", "claim", "-" if from_stdin else link]
    result = run_cli(monkeypatch, handler, argv, stdin=f"{link}\n" if from_stdin else None)
    assert result.exit_code == 0, result.output
    assert seen == [f"{server}/api/login/methods", f"{server}/api/login/claim"]


@pytest.mark.parametrize(
    "link", ["other.example/login#claim=clm-1", "//other.example/login#claim=clm-1", "https:///login#claim=clm-1"]
)
def test_auth_claim_refuses_a_link_whose_server_cannot_be_read(monkeypatch: pytest.MonkeyPatch, link: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"no request may be sent, got {request.url}")

    result = run_cli(monkeypatch, handler, ["auth", "claim", link])
    assert result.exit_code == 2, result.output
    assert "the pasted link must start with http:// or https:// and its server" in visible(result.output)


def test_auth_claim_reads_the_token_under_the_served_fragment_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/methods":
            return _methods_response("token")
        assert json.loads(request.content) == {"token": "clm-xyz"}
        return data_response({"token": "sk-live", "user_id": "u1"})

    result = run_cli(monkeypatch, handler, ["auth", "claim", "https://host/signin#claim=decoy&token=clm-xyz"])
    assert result.exit_code == 0, result.output


def test_auth_claim_refuses_a_link_without_the_served_fragment_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/login/methods", "no exchange may be attempted"
        return _methods_response("token")

    result = run_cli(monkeypatch, handler, ["auth", "claim", "https://host/login#claim=clm-xyz"])
    assert result.exit_code != 0
    assert "the pasted link carries no token= fragment" in " ".join(result.output.split())


def test_auth_claim_refuses_a_link_carrying_the_fragment_key_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/login/methods", "no exchange may be attempted"
        return _methods_response("claim")

    result = run_cli(monkeypatch, handler, ["auth", "claim", "https://host/login#claim=a&claim=b"])
    assert result.exit_code != 0
    assert "the pasted link carries 2 claim= fragments; exactly one is expected" in visible(result.output)


def test_auth_claim_accepts_a_bare_token_without_a_discovery_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        assert json.loads(request.content) == {"token": "clm-bare"}
        return data_response({"token": "sk-live", "user_id": "u1"})

    result = run_cli(monkeypatch, handler, ["auth", "claim", "clm-bare"])
    assert result.exit_code == 0, result.output
    assert seen == ["/api/login/claim"]


def test_auth_claim_404_renders_uniform_message(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("unknown or already used claim token", 404)

    result = run_cli(monkeypatch, handler, ["auth", "claim", "clm-nope"])
    assert result.exit_code != 0
    assert "unknown or already used claim token" in result.output


def test_auth_claim_reads_token_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/login/claim"
        seen.update(json.loads(request.content))
        return data_response({"api_key": "sk-x"})

    result = run_cli(monkeypatch, handler, ["auth", "claim", "-"], stdin="  tok-123  \n")
    assert result.exit_code == 0, result.output
    assert seen["token"] == "tok-123"


def test_auth_claim_reads_url_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/methods":
            return _methods_response("claim")
        seen.update(json.loads(request.content))
        return data_response({"api_key": "sk-x"})

    result = run_cli(monkeypatch, handler, ["auth", "claim", "-"], stdin="https://host/login#claim=tok-123\n")
    assert result.exit_code == 0, result.output
    assert seen["token"] == "tok-123"


def test_member_actions_list_renders_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/auth/member-actions"
        assert request.headers["x-api-key"] == "test-key"
        return data_response(
            {
                "actions": [
                    {
                        "key": "k-invite",
                        "label": "Invite a member",
                        "provider_name": "Alpha",
                        "scope": "page",
                        "destructive": False,
                        "input_schema": {"type": "object"},
                        "result_schema": {"type": "object"},
                    }
                ]
            }
        )

    result = run_cli(monkeypatch, handler, ["auth", "member-actions", "list"])
    assert result.exit_code == 0, result.output
    # The catalog rows render by their opaque key, label and the owning provider's name.
    assert "k-invite" in result.output
    assert "Invite a member" in result.output
    assert "Alpha" in result.output


def test_member_actions_list_json_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(
            {
                "actions": [
                    {"key": "k-1", "label": "L", "provider_name": "Alpha", "scope": "member_row", "destructive": True}
                ]
            }
        )

    result = run_cli(monkeypatch, handler, ["auth", "member-actions", "list"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["actions"][0]["key"] == "k-1"


def _catalog_response(key: str, *, ends_account: str | None) -> httpx.Response:
    return data_response(
        {
            "actions": [
                {"key": "k-other", "label": "Another action", "ends_account": None},
                {"key": key, "label": "Remove user", "ends_account": ends_account},
            ]
        }
    )


def test_member_actions_invoke_sends_the_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _catalog_response("k-invite", ends_account=None)
        assert request.url.path == "/api/auth/member-actions/invoke"
        seen.update(json.loads(request.content))
        return data_response({"result": {"login_path": "/login#claim=tok"}})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "auth",
            "member-actions",
            "invoke",
            "--action-key",
            "k-invite",
            "--target-handle",
            "h-row1",
            "--input",
            '{"role": "editor"}',
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen == {"action_key": "k-invite", "target_handle": "h-row1", "input": {"role": "editor"}}
    # The opaque result renders.
    assert "/login#claim=tok" in result.output


def test_member_actions_invoke_page_action_omits_the_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _catalog_response("k-page", ends_account=None)
        seen.update(json.loads(request.content))
        return data_response({"result": {}})

    result = run_cli(
        monkeypatch,
        handler,
        ["auth", "member-actions", "invoke", "--action-key", "k-page", "--input", "{}"],
    )
    assert result.exit_code == 0, result.output
    # A page-scoped action carries no target handle and an empty input.
    assert seen == {"action_key": "k-page", "target_handle": None, "input": {}}


def test_member_actions_invoke_reads_input_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _catalog_response("k-1", ends_account=None)
        seen.update(json.loads(request.content))
        return data_response({"result": {}})

    result = run_cli(
        monkeypatch,
        handler,
        ["auth", "member-actions", "invoke", "--action-key", "k-1", "--input-file", "-"],
        stdin='{"email": "alice@example.com"}',
    )
    assert result.exit_code == 0, result.output
    assert seen["input"] == {"email": "alice@example.com"}


def test_member_actions_invoke_error_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _catalog_response("k-1", ends_account=None)
        return error_response("invalid action input", 422)

    result = run_cli(
        monkeypatch,
        handler,
        ["auth", "member-actions", "invoke", "--action-key", "k-1", "--input", '{"role": 5}'],
    )
    assert result.exit_code != 0
    assert "invalid action input" in result.output


_MEMBERS = {
    "members": [
        {"id": "p-9", "handle": None, "action_keys": [], "principals": []},
        {
            "id": "m-1",
            "handle": "h-1",
            "action_keys": ["k-end"],
            "principals": [{"user_id": "u-1", "display_name": "Alice"}, {"user_id": "u-2", "display_name": "Al"}],
        },
        {"id": "m-2", "handle": "h-2", "action_keys": ["k-end"], "principals": []},
    ],
    "invites": [],
}


def _end_account(
    monkeypatch: pytest.MonkeyPatch,
    extra: list[str],
    *,
    ends_account: str = "member",
    handle: str | None = "h-1",
    action_input: dict | None = None,
    stdin: str | None = None,
) -> tuple[Result, list[str], list[dict]]:
    """Invoke an action that ends an account; the principals whose end was read, and the bodies sent."""
    read: list[str] = []
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/auth/member-actions":
            return _catalog_response("k-end", ends_account=ends_account)
        if path == "/api/auth/members":
            return data_response(_MEMBERS)
        if request.method == "GET":
            user = path.removeprefix("/api/auth/principals/").removesuffix("/end")
            read.append(user)
            owns = [{"kind": "hooks", "noun": "hooks", "names": [f"{user}-hook"]}]
            holder = {"kind": "preset", "tag": "presets", "name": "p", "locator": {}, "summary": "preset 'p'"}
            used = {"kind": "hooks", "noun": "hook", "name": f"{user}-hook", "holders": [holder]}
            return data_response({"owns": owns, "used_by_others": [used]})
        bodies.append(json.loads(request.content))
        return data_response({"result": {}})

    argv = ["auth", "member-actions", "invoke", "--action-key", "k-end", "--input", json.dumps(action_input or {})]
    if handle is not None:
        argv += ["--target-handle", handle]
    return run_cli(monkeypatch, handler, [*argv, *extra], json_output=True, stdin=stdin), read, bodies


@pytest.mark.parametrize(
    ("extra", "stdin", "asked", "sent"),
    [([], "y\n", True, True), ([], "n\n", True, False), ([], "", True, False), (["--yes"], None, False, True)],
)
def test_member_actions_invoke_reads_and_asks_before_an_action_that_ends_an_account(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], stdin: str | None, asked: bool, sent: bool
) -> None:
    result, read, bodies = _end_account(monkeypatch, extra, action_input={"owned": "keep"}, stdin=stdin)
    assert (result.exit_code == 0) is sent, result.output
    assert read == ["u-1", "u-2"]
    assert result.stderr.splitlines()[:6] == [
        "Owns 2 hooks",
        "Used by others:",
        "hook u-1-hook — preset 'p'",
        "hook u-2-hook — preset 'p'",
        "Keep them as mine",
        "Their sessions end; their keys and private connections go; their command sandbox and its disks go.",
    ]
    assert ("Remove Alice, Al?" in result.stderr) is asked
    assert bodies == ([{"action_key": "k-end", "target_handle": "h-1", "input": {"owned": "keep"}}] if sent else [])
    if sent:
        assert json.loads(result.stdout) == {"result": {}}


def test_member_actions_invoke_reads_the_one_principal_the_input_names(monkeypatch: pytest.MonkeyPatch) -> None:
    result, read, bodies = _end_account(
        monkeypatch, [], ends_account="login", action_input={"login": "u-2", "owned": "delete"}, stdin="y\n"
    )
    assert result.exit_code == 0, result.output
    assert read == ["u-2"]
    assert "Owns 1 hooks" in result.stderr
    assert "Remove Al?" in result.stderr
    assert len(bodies) == 1


def test_member_actions_invoke_ends_a_member_of_no_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    result, read, bodies = _end_account(monkeypatch, [], handle="h-2", stdin="y\n")
    assert result.exit_code == 0, result.output
    assert read == []
    assert "Owns nothing." in result.stderr
    assert "Remove m-2?" in result.stderr
    assert len(bodies) == 1


@pytest.mark.parametrize(
    ("ends_account", "handle", "action_input", "said"),
    [
        ("member", "h-1", {}, "'owned' of --input: Alice, Al owns things: choose to keep or delete them"),
        (
            "member",
            "h-1",
            {"owned": ["keep"]},
            "'owned' of --input: Alice, Al owns things: choose to keep or delete them",
        ),
        ("member", "h-gone", {"owned": "keep"}, "--target-handle: names no member this action acts on"),
        ("member", None, {"owned": "keep"}, "--target-handle: names no member this action acts on"),
        ("login", "h-1", {"owned": "keep"}, "--input: 'login' names one of the member's principals: u-1, u-2"),
        ("login", "h-1", {"login": ["u-1"]}, "--input: 'login' names one of the member's principals: u-1, u-2"),
    ],
)
def test_member_actions_invoke_refuses_an_end_it_cannot_read_or_that_misses_its_choice(
    monkeypatch: pytest.MonkeyPatch, ends_account: str, handle: str | None, action_input: dict, said: str
) -> None:
    result, _read, bodies = _end_account(
        monkeypatch, ["--yes"], ends_account=ends_account, handle=handle, action_input=action_input
    )
    assert result.exit_code == 2
    assert said in visible(result.stderr)
    assert bodies == []


def test_member_actions_invoke_leaves_a_key_the_catalog_lacks_to_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _catalog_response("k-end", ends_account="member")
        return error_response("no such action", 404)

    result = run_cli(monkeypatch, handler, ["auth", "member-actions", "invoke", "--action-key", "k-gone"])
    assert result.exit_code == 1
    assert "no such action" in result.output
