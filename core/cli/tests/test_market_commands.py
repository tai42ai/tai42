"""``tai marketplace`` commands against a fake server.

Each command's request shaping (path, query params, JSON body), the envelope
rendering, and the typed-error surfacing are exercised through the shared remote
harness (an httpx ``MockTransport``), so no request leaves the process.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tai42_cli.commands import marketplace as marketplace_cmd

from .remote_harness import data_response, error_response, run_cli, strip_ansi, visible


def _capture():
    """A handler that records the last request and answers a canned data envelope;
    returns ``(handler, captured)`` where ``captured`` is filled per call."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["query"] = request.url.query.decode()
        captured["body"] = json.loads(request.content) if request.content else None
        return data_response(captured.get("_payload", {"listings": []}))

    return handler, captured


# -- search ------------------------------------------------------------------


def test_search_positional_becomes_q_with_facets(monkeypatch) -> None:
    handler, captured = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "search", "uuid", "--kind", "tool"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/search"
    params = httpx.QueryParams(captured["query"])
    assert params.get("q") == "uuid"
    assert params.get("kind") == "tool"


def test_search_no_positional_sends_no_q(monkeypatch) -> None:
    handler, captured = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "search", "--tier", "official"])
    assert result.exit_code == 0, result.output
    params = httpx.QueryParams(captured["query"])
    assert "q" not in params
    assert params.get("tier") == "official"


def test_search_repeated_tag_becomes_repeated_tags_param(monkeypatch) -> None:
    handler, captured = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "search", "--tag", "a", "--tag", "b"])
    assert result.exit_code == 0, result.output
    # Never comma-joined: each --tag is its own repeated tags query param.
    assert captured["query"].count("tags=") == 2
    assert httpx.QueryParams(captured["query"]).get_list("tags") == ["a", "b"]


# -- info --------------------------------------------------------------------


def test_info_splits_ref_into_the_path(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {"ref": "tai42/toolbox"}
    result = run_cli(monkeypatch, handler, ["marketplace", "info", "tai42/toolbox"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/plugins/tai42/toolbox"


def test_info_malformed_ref_is_a_usage_error(monkeypatch) -> None:
    handler, _ = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "info", "noslash"])
    assert result.exit_code != 0
    assert "namespace/name" in result.output


# -- categories / installed --------------------------------------------------


def test_categories_issues_the_get(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = ["dev", "data"]
    result = run_cli(monkeypatch, handler, ["marketplace", "categories"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/categories"


def test_kinds_issues_the_get(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = ["tool", "agent-kind"]
    result = run_cli(monkeypatch, handler, ["marketplace", "kinds"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/kinds"


def test_installed_json_passthrough(monkeypatch) -> None:
    handler, captured = _capture()
    payload = {
        "installed": [
            {
                "ref": "tai42/toolbox",
                "version": "1.0.0",
                "latest": "2.0.0",
                "update_available": True,
                "incompatible_newer": None,
                "compat": {"status": "compatible", "reason": None},
            }
        ],
    }
    captured["_payload"] = payload
    result = run_cli(monkeypatch, handler, ["marketplace", "installed"], json_output=True)
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/installed"
    assert json.loads(result.output) == payload


def test_installed_table_shows_compat_status(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {
        "installed": [
            {
                "ref": "tai42/toolbox",
                "version": "1.0.0",
                "latest": None,
                "update_available": False,
                "incompatible_newer": "2.0.0",
                "compat": {"status": "incompatible", "reason": "needs a newer core"},
            }
        ],
    }
    result = run_cli(monkeypatch, handler, ["marketplace", "installed"])
    assert result.exit_code == 0, result.output
    # The compat STATUS lands in its own table column.
    assert "incompatible" in result.output


# -- install / uninstall / update bodies -------------------------------------


def test_install_posts_ref_and_version(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {"ref": "tai42/toolbox"}
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "tai42/toolbox", "--version", "1.2.3"])
    assert result.exit_code == 0, result.output
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/marketplace/install"
    assert captured["body"] == {"ref": "tai42/toolbox", "version": "1.2.3"}


def test_install_mount_and_accept_public_routes_in_body(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {"ref": "acme/relay"}
    result = run_cli(
        monkeypatch,
        handler,
        ["marketplace", "install", "acme/relay", "--mount", "relay=channels/relay-2", "--accept-public-routes"],
    )
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/install"
    assert captured["body"] == {
        "ref": "acme/relay",
        "route_mounts": {"relay": "channels/relay-2"},
        "accept_public_routes": True,
    }


def test_install_duplicate_mount_item_is_a_usage_error(monkeypatch) -> None:
    handler, _ = _capture()
    result = run_cli(
        monkeypatch, handler, ["marketplace", "install", "acme/relay", "--mount", "relay=a", "--mount", "relay=b"]
    )
    assert result.exit_code != 0
    assert "more than once" in result.output


def test_install_mount_without_a_base_names_its_form(monkeypatch) -> None:
    handler, captured = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/relay", "--mount", "relay"])
    assert result.exit_code == 2
    assert "expected item=base" in visible(result.output)
    assert captured == {}


def test_install_dry_run_previews_and_does_not_install(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {
        "ref": "acme/relay",
        "version": "1.0.0",
        "items": [
            {
                "item": "relay",
                "base": "relay",
                "routes": [{"path": "/status", "full_path": "/api/relay/status", "methods": ["GET"], "public": True}],
            }
        ],
        "collisions": [],
        "new_public_routes": [{"item": "relay", "full_path": "/api/relay/status", "methods": ["GET"]}],
        "requires_public_acceptance": True,
    }
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/relay", "--dry-run"])
    assert result.exit_code == 0, result.output
    # A dry-run hits ONLY the preview door, never the install door.
    assert captured["path"] == "/api/marketplace/install/preview"
    assert captured["body"] == {"ref": "acme/relay"}
    assert "/api/relay/status" in result.output


def test_install_dry_run_exits_nonzero_on_collision(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {
        "ref": "acme/relay",
        "version": "1.0.0",
        "items": [],
        "collisions": [
            {
                "item": "relay",
                "full_path": "/api/relay/status",
                "methods": ["GET"],
                "conflict_owner": "core",
                "conflict_path": "/api/relay/status",
            }
        ],
        "new_public_routes": [],
        "requires_public_acceptance": False,
    }
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/relay", "--dry-run"])
    assert result.exit_code == 1
    assert "collision" in result.output


def _route_capture(preview_payload: dict, action_payload: dict):
    """A handler that routes ``/install/preview`` to ``preview_payload`` and any
    other POST to ``action_payload``; returns ``(handler, calls)`` recording every
    request so a test can assert both the preview and the mutating post."""
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append({"method": request.method, "path": request.url.path, "body": body})
        if request.url.path.endswith("/install/preview"):
            return data_response(preview_payload)
        return data_response(action_payload)

    return handler, calls


def _last(calls: list[dict], suffix: str) -> dict | None:
    """The last recorded call whose path ends with ``suffix`` (never the preview)."""
    hits = [c for c in calls if c["path"].endswith(suffix) and not c["path"].endswith("/install/preview")]
    return hits[-1] if hits else None


def test_install_env_and_secret_land_in_body(monkeypatch) -> None:
    handler, calls = _route_capture({"missing_env": [], "delivery": "descriptor"}, {"ref": "acme/iota"})
    result = run_cli(
        monkeypatch,
        handler,
        ["marketplace", "install", "acme/iota", "--env", "IOTA_TOKEN=abc", "--secret", "IOTA_EXTRA"],
    )
    assert result.exit_code == 0, result.output
    install = _last(calls, "/install")
    assert install is not None
    assert install["body"] == {"ref": "acme/iota", "env": {"IOTA_TOKEN": "abc"}, "secret_keys": ["IOTA_EXTRA"]}


def test_install_uncovered_required_env_exits_nonzero_and_names_it(monkeypatch) -> None:
    handler, calls = _route_capture({"missing_env": ["IOTA_TOKEN", "KAPPA_KEY"]}, {"ref": "acme/iota"})
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/iota", "--env", "IOTA_TOKEN=abc"])
    assert result.exit_code != 0
    # The still-missing var is named; the supplied one is not re-reported.
    assert "KAPPA_KEY" in result.output
    # The install is refused BEFORE it is posted — only the preview ran.
    assert _last(calls, "/install") is None


def test_install_supplied_required_env_proceeds(monkeypatch) -> None:
    handler, calls = _route_capture({"missing_env": ["IOTA_TOKEN"]}, {"ref": "acme/iota"})
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/iota", "--env", "IOTA_TOKEN=abc"])
    assert result.exit_code == 0, result.output
    install = _last(calls, "/install")
    assert install is not None
    assert install["body"]["env"] == {"IOTA_TOKEN": "abc"}


def test_install_duplicate_env_key_is_a_usage_error(monkeypatch) -> None:
    handler, _ = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/iota", "--env", "K=a", "--env", "K=b"])
    assert result.exit_code != 0
    assert "more than once" in strip_ansi(result.output)


def test_install_dry_run_shows_delivery_and_required_env(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {
        "ref": "acme/iota",
        "delivery": "descriptor",
        "required_env": [{"name": "IOTA_TOKEN", "secret": True}],
        "missing_env": ["IOTA_TOKEN"],
        "items": [],
        "collisions": [],
    }
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/iota", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/install/preview"
    out = strip_ansi(result.output)
    assert "delivery: descriptor" in out
    assert "IOTA_TOKEN" in out
    assert "secret" in out


@pytest.mark.parametrize("command", ["install", "update"])
def test_dry_run_names_as_missing_only_the_settings_not_given_with_it(monkeypatch, command: str) -> None:
    handler, calls = _route_capture({"missing_env": ["IOTA_TOKEN", "KAPPA_KEY"]}, {})
    args = ["marketplace", command, "acme/iota", "--dry-run", "--env", "IOTA_TOKEN=abc"]
    assert run_cli(monkeypatch, handler, args).stdout == "missing env (supply with --env): KAPPA_KEY\n"
    assert json.loads(run_cli(monkeypatch, handler, ["--json", *args]).stdout) == {"missing_env": ["KAPPA_KEY"]}
    # The value stays with the caller: a preview reads none.
    assert [call["body"] for call in calls] == [{"ref": "acme/iota"}] * 2


@pytest.mark.parametrize("command", ["install", "update"])
def test_dry_run_given_every_missing_setting_names_none(monkeypatch, command: str) -> None:
    handler, _ = _route_capture({"delivery": "descriptor", "missing_env": ["IOTA_TOKEN"]}, {})
    result = run_cli(
        monkeypatch, handler, ["marketplace", command, "acme/iota", "--dry-run", "--env", "IOTA_TOKEN=abc"]
    )
    assert (result.exit_code, result.stdout) == (0, "delivery: descriptor\n")


def test_install_dry_run_strips_control_characters_from_every_line(monkeypatch) -> None:
    dirty = "x\x07\x9b"
    route = {"full_path": dirty, "methods": [dirty], "public": True}
    preview = {
        "delivery": dirty,
        "required_env": [{"name": dirty, "secret": True}],
        "missing_env": [dirty],
        "items": [{"item": dirty, "base": dirty, "routes": [route]}],
        "collisions": [{**route, "conflict_owner": dirty, "conflict_path": dirty}],
        "new_public_routes": [route],
        "requires_public_acceptance": True,
    }
    result = run_cli(
        monkeypatch, lambda r: data_response(preview), ["marketplace", "install", "acme/iota", "--dry-run"]
    )
    assert result.stdout.splitlines() == [
        "delivery: x",
        "required env:",
        "  x [secret]",
        "missing env (supply with --env): x",
        "item x (base x):",
        "  x x [public]",
        "collision: x x clashes with x x — remap the item base",
        "public routes answer WITHOUT authentication; pass --accept-public-routes to accept them:",
        "  x x",
    ]


def test_install_dry_run_keeps_a_value_with_a_line_break_on_its_line(monkeypatch) -> None:
    broken = "A\n  B [plain]\tC"
    shown = "A B [plain] C"
    route = {"full_path": broken, "methods": [broken], "public": True}
    preview = {
        "delivery": broken,
        "required_env": [{"name": broken, "secret": True}],
        "missing_env": [broken],
        "items": [{"item": broken, "base": broken, "routes": [route]}],
        "collisions": [{**route, "conflict_owner": broken, "conflict_path": broken}],
        "new_public_routes": [route],
        "requires_public_acceptance": True,
    }
    result = run_cli(
        monkeypatch, lambda r: data_response(preview), ["marketplace", "install", "acme/iota", "--dry-run"]
    )
    assert result.stdout.splitlines() == [
        f"delivery: {shown}",
        "required env:",
        f"  {shown} [secret]",
        f"missing env (supply with --env): {shown}",
        f"item {shown} (base {shown}):",
        f"  {shown} {shown} [public]",
        f"collision: {shown} {shown} clashes with {shown} {shown} — remap the item base",
        "public routes answer WITHOUT authentication; pass --accept-public-routes to accept them:",
        f"  {shown} {shown}",
    ]


def test_install_strips_control_characters_from_the_missing_env_it_names(monkeypatch) -> None:
    handler, _ = _route_capture({"missing_env": ["IOTA\x07_TOKEN\x9b"]}, {})
    result = run_cli(monkeypatch, handler, ["marketplace", "install", "acme/iota"])
    assert (result.exit_code, result.stderr) == (1, "missing required env (supply with --env): IOTA_TOKEN\n")


def test_update_env_and_secret_land_in_body(monkeypatch) -> None:
    handler, calls = _route_capture({"missing_env": []}, {"ref": "acme/iota"})
    result = run_cli(
        monkeypatch,
        handler,
        ["marketplace", "update", "acme/iota", "--env", "IOTA_TOKEN=abc", "--secret", "IOTA_EXTRA"],
    )
    assert result.exit_code == 0, result.output
    update = _last(calls, "/update")
    assert update is not None
    assert update["body"] == {"ref": "acme/iota", "env": {"IOTA_TOKEN": "abc"}, "secret_keys": ["IOTA_EXTRA"]}


def test_update_dry_run_previews_only(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {"delivery": "descriptor", "required_env": [], "items": [], "collisions": []}
    result = run_cli(monkeypatch, handler, ["marketplace", "update", "acme/iota", "--dry-run"])
    assert result.exit_code == 0, result.output
    # A dry-run update hits only the shared preview door, never the update door.
    assert captured["path"] == "/api/marketplace/install/preview"
    assert "delivery: descriptor" in strip_ansi(result.output)


def test_update_takes_the_option_its_preview_names_for_public_routes(monkeypatch) -> None:
    preview = {
        "requires_public_acceptance": True,
        "new_public_routes": [{"item": "iota", "full_path": "/api/iota/hook", "methods": ["POST"]}],
    }
    handler, calls = _route_capture(preview, {"ref": "acme/iota"})
    shown = run_cli(monkeypatch, handler, ["marketplace", "update", "acme/iota", "--dry-run"])
    assert shown.stdout.splitlines() == [
        "public routes answer WITHOUT authentication; pass --accept-public-routes to accept them:",
        "  POST /api/iota/hook",
    ]
    result = run_cli(monkeypatch, handler, ["marketplace", "update", "acme/iota", "--accept-public-routes"])
    assert result.exit_code == 0, result.output
    update = _last(calls, "/update")
    assert update is not None
    assert update["body"] == {"ref": "acme/iota", "accept_public_routes": True}


def test_update_uncovered_required_env_exits_nonzero(monkeypatch) -> None:
    handler, calls = _route_capture({"missing_env": ["KAPPA_KEY"]}, {"ref": "acme/iota"})
    result = run_cli(monkeypatch, handler, ["marketplace", "update", "acme/iota"])
    assert result.exit_code != 0
    assert "KAPPA_KEY" in result.output
    assert _last(calls, "/update") is None


def _shipped(connector_id: str, *, plugin: str = "toolbox", others: int | None = 0) -> dict:
    return {
        "id": connector_id,
        "noun": {"one": "account", "many": "accounts"},
        "source": {"kind": "marketplace", "item": connector_id, "plugin": plugin},
        "others_connected": others,
    }


_CUSTOM = {
    "id": "notes_0a1b2c3d",
    "noun": {"one": "account", "many": "accounts"},
    "source": {"kind": "custom"},
    "others_connected": None,
}


def _connected(connector_id: str, *, own: bool = True, state: str = "connected") -> dict:
    return {"connector_id": connector_id, "values": {} if own else None, "state": state}


def _ended(connector_id: str, count: int) -> dict:
    return {
        "connector_id": connector_id,
        "display_name": connector_id.title(),
        "noun": {"one": "account", "many": "accounts"},
        "revoked_connections": count,
    }


def _uninstall_server(connectors: list[dict], connections: list[dict], ended: list[dict]):
    """A server holding ``connectors`` and ``connections``; returns ``(handler, posts, receipt)``."""
    posts: list[tuple[str, Any]] = []
    receipt = {"ref": "acme/toolbox", "uninstalled": True, "notes": [], "connectors_ended": ended}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            answers = {"/api/connectors": {"connectors": connectors}, "/api/connections": {"items": connections}}
            return data_response(answers[request.url.path])
        posts.append((request.url.path, json.loads(request.content)))
        return data_response(receipt)

    return handler, posts, receipt


_UNINSTALL = ["marketplace", "uninstall", "acme/toolbox"]
_UNINSTALL_POST = ("/api/marketplace/uninstall", {"ref": "acme/toolbox"})


@pytest.mark.parametrize(
    ("options", "answer", "sent"), [([], "y\n", True), ([], "n\n", False), (["--yes"], None, True)]
)
def test_uninstall_says_what_it_revokes_and_asks(monkeypatch, options: list[str], answer: str | None, sent) -> None:
    handler, posts, _ = _uninstall_server(
        [_shipped("mail", others=2), _shipped("files"), _shipped("board"), _shipped("other", plugin="kit"), _CUSTOM],
        [
            _connected("mail"),
            _connected("mail", own=False),
            _connected("files"),
            _connected("board", state="revoked"),
            _connected("other"),
        ],
        [_ended("mail", 3), _ended("files", 1), _ended("board", 0)],
    )
    result = run_cli(monkeypatch, handler, [*_UNINSTALL, *options], stdin=answer)
    assert result.exit_code == (0 if sent else 1), result.output
    assert result.stderr.startswith("This revokes 3 accounts (2 of other people)\nThis revokes 1 account\n")
    assert ("Uninstall acme/toolbox?" in result.stderr) == (not options)
    assert posts == ([_UNINSTALL_POST] if sent else [])
    revoked = ["Revoked 3 accounts of mail.", "Revoked 1 account of files.", "Revoked 0 accounts of board."]
    assert result.stdout.strip().splitlines()[-3:] == (revoked if sent else [])
    assert "connectors_ended" not in result.stdout


@pytest.mark.parametrize("connectors", [[], [_shipped("mail")]])
def test_uninstall_that_revokes_nothing_does_not_ask(monkeypatch, connectors: list[dict]) -> None:
    handler, posts, _ = _uninstall_server(connectors, [], [])
    result = run_cli(monkeypatch, handler, _UNINSTALL)
    assert (result.exit_code, result.stderr) == (0, "")
    assert posts == [_UNINSTALL_POST]


@pytest.mark.parametrize(
    ("connections", "answer", "said"),
    [
        ([], None, "How many accounts of other people this revokes is not shown to you\n"),
        (
            [_connected("mail"), _connected("mail", own=False)],
            "y\n",
            "This revokes 1 account of yours; how many of other people is not shown to you\nUninstall acme/toolbox?",
        ),
    ],
    ids=["none-of-the-caller-s", "one-of-the-caller-s"],
)
def test_uninstall_by_one_not_shown_the_others_count_says_so_and_prints_the_servers_refusal(
    monkeypatch, connections: list[dict], answer: str | None, said: str
) -> None:
    serving, _, _ = _uninstall_server([_shipped("mail", others=None)], connections, [])

    def handler(request: httpx.Request) -> httpx.Response:
        return serving(request) if request.method == "GET" else httpx.Response(403, json={"error": "admins alone"})

    result = run_cli(monkeypatch, handler, _UNINSTALL, stdin=answer)
    assert result.exit_code != 0
    assert result.stderr.startswith(said)
    assert "admins alone" in result.stderr


def test_uninstall_json_prints_the_answer_as_it_is(monkeypatch) -> None:
    handler, _, receipt = _uninstall_server([_shipped("mail")], [_connected("mail")], [_ended("mail", 1)])
    result = run_cli(monkeypatch, handler, [*_UNINSTALL, "--yes"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == receipt


def _no_http(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"--offline made an HTTP request: {request.method} {request.url}")


_OFFLINE_RECEIPT = {
    "ref": "tai42/toolbox",
    "uninstalled": True,
    "manifest_written": True,
    "notes": ["next start"],
    "connectors_ended": [_ended("mail", 2)],
}


def test_register_offline_uninstall_installs_the_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(marketplace_cmd, "_offline_uninstall", None)

    def handler(ref: str, *, confirm: Any) -> dict:
        return {}

    marketplace_cmd.register_offline_uninstall(handler)
    assert marketplace_cmd._offline_uninstall is handler


def test_uninstall_offline_unregistered_reports_the_missing_server_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(marketplace_cmd, "_offline_uninstall", None)
    result = run_cli(monkeypatch, _no_http, ["marketplace", "uninstall", "tai42/toolbox", "--offline"])
    assert result.exit_code != 0
    assert "needs the server package" in visible(result.output)


def test_uninstall_offline_runs_the_registered_handler_with_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(ref: str, *, confirm: Any) -> dict:
        seen.append(ref)
        return _OFFLINE_RECEIPT

    monkeypatch.setattr(marketplace_cmd, "_offline_uninstall", handler)
    result = run_cli(
        monkeypatch, _no_http, ["marketplace", "uninstall", "tai42/toolbox", "--offline"], json_output=True
    )
    assert result.exit_code == 0, result.output
    assert seen == ["tai42/toolbox"]
    assert json.loads(result.output) == _OFFLINE_RECEIPT


@pytest.mark.parametrize(
    ("options", "answer", "removed"), [([], "y\n", True), ([], "n\n", False), (["--yes"], None, True)]
)
def test_uninstall_offline_says_what_it_revokes_and_asks(
    monkeypatch: pytest.MonkeyPatch, options: list[str], answer: str | None, removed: bool
) -> None:
    done: list[str] = []
    noun = {"one": "account", "many": "accounts"}

    def handler(ref: str, *, confirm: Any) -> dict:
        confirm(
            [
                {"connector_id": "mail", "noun": noun, "connections": 2},
                {"connector_id": "files", "noun": noun, "connections": 0},
            ]
        )
        done.append(ref)
        return _OFFLINE_RECEIPT

    monkeypatch.setattr(marketplace_cmd, "_offline_uninstall", handler)
    args = ["marketplace", "uninstall", "tai42/toolbox", "--offline", *options]
    result = run_cli(monkeypatch, _no_http, args, stdin=answer)
    assert result.exit_code == (0 if removed else 1), result.output
    assert result.stderr.startswith("This revokes 2 accounts\n")
    assert result.stderr.count("This revokes") == 1
    assert ("Uninstall tai42/toolbox?" in result.stderr) == (not options)
    assert done == (["tai42/toolbox"] if removed else [])
    assert ("Revoked 2 accounts of mail." in result.stdout) == removed


def test_update_posts_ref_without_version_when_omitted(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {"ref": "tai42/toolbox"}
    result = run_cli(monkeypatch, handler, ["marketplace", "update", "tai42/toolbox"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/update"
    assert captured["body"] == {"ref": "tai42/toolbox"}


# -- upgrade --all -------------------------------------------------------------


def test_upgrade_all_posts_and_renders_the_report(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {
        "results": [
            {"ref": "tai42/a", "outcome": "upgraded", "detail": "1.0.0 -> 1.2.0"},
            {"ref": "tai42/b", "outcome": "no-compatible-version", "detail": "no published version supports 0.3.0"},
        ],
        "recycle": None,
        "awaiting_respawn": [{"name": "backend-1", "keys": ["TAI_BUS_HEARTBEAT_TTL"]}],
    }
    result = run_cli(monkeypatch, handler, ["marketplace", "upgrade", "--all"])
    assert result.exit_code == 0, result.output
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/marketplace/upgrade-all"
    assert "upgraded" in result.output
    assert "no-compatible-version" in result.output
    assert "backend-1" in result.output


def test_upgrade_without_all_is_a_usage_error(monkeypatch) -> None:
    handler, captured = _capture()
    result = run_cli(monkeypatch, handler, ["marketplace", "upgrade"])
    assert result.exit_code != 0
    # Rich styles the option token, splitting the dashes under forced colour;
    # assert on the de-styled visible text.
    assert "--all" in strip_ansi(result.output)
    assert "path" not in captured  # refused before any request


# -- error surfacing ---------------------------------------------------------


def test_conflict_error_envelope_surfaces_nonzero(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("tai42/toolbox is already installed", 409)

    result = run_cli(monkeypatch, handler, ["marketplace", "install", "tai42/toolbox"])
    assert result.exit_code != 0
    assert "already installed" in result.output


def test_install_failure_prints_the_restored_notice_on_its_own_line(monkeypatch) -> None:
    message = "manifest reload failed\nthe previous plugin environment was restored"

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(message, 500)

    result = run_cli(monkeypatch, handler, ["marketplace", "install", "tai42/toolbox"])
    assert result.exit_code == 1
    assert strip_ansi(result.output).splitlines() == [
        "Error (HTTP 500): manifest reload failed",
        "the previous plugin environment was restored",
    ]


def test_advisories_issues_the_get(monkeypatch) -> None:
    handler, captured = _capture()
    captured["_payload"] = {"advisories": [], "fetched_at": "2026-06-01T00:00:00+00:00"}
    result = run_cli(monkeypatch, handler, ["marketplace", "advisories"])
    assert result.exit_code == 0, result.output
    assert captured["path"] == "/api/marketplace/advisories"
