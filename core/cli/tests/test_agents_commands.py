"""``tai agents`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import click
import httpx
import pytest

from tai42_cli import app as app_module

from .remote_harness import data_response, error_response, run_cli, table_cell, visible


def test_agents_list_prints_the_named_columns_and_json_the_whole_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {
        "items": [
            {
                "name": "assistant",
                "kind": "neutral",
                "version": 3,
                "owner": "alice",
                "visibility": "shared",
                "shared_with": ["bob"],
                "enabled": True,
            }
        ],
        "total": 1,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/agents")
        return data_response(answer)

    result = run_cli(monkeypatch, handler, ["agents", "list"])
    assert result.exit_code == 0, result.output
    header, _, row = result.output.splitlines()
    assert header.split() == ["name", "kind", "active_version", "owner", "visibility", "enabled"]
    assert row.split() == ["assistant", "neutral", "3", "alice", "shared", "true"]

    raw = run_cli(monkeypatch, handler, ["agents", "list"], json_output=True)
    assert raw.exit_code == 0, raw.output
    assert json.loads(raw.output) == answer


def test_agents_get_reads_one_template(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/agents/assistant")
        return data_response({"name": "assistant", "version": 1, "kind": "neutral"})

    result = run_cli(monkeypatch, handler, ["agents", "get", "assistant"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["kind"] == "neutral"


def test_agents_get_prints_each_folder_list_as_its_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = {"name": "guide", "source": "guides", "files": ["guides/a.md"]}
    kind_folder = {"name": "docs", "source": "notes", "files": ["notes/n.md"]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/agents/assistant")
        return data_response({"name": "assistant", "skills": [skill], "kind_folders": [kind_folder]})

    result = run_cli(monkeypatch, handler, ["agents", "get", "assistant"])
    assert result.exit_code == 0, result.output
    rows = {line.split()[0]: line for line in result.output.splitlines() if line.split()}
    assert json.dumps([skill]) in rows["skills"]
    assert json.dumps([kind_folder]) in rows["kind_folders"]


def test_agents_get_version_prints_the_document_s_fields_as_rows_and_json_the_whole_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = {
        "version": 2,
        "body": {"kind": "neutral", "instructions": "Be brief.", "tools": ["docs_*"]},
        "tags": ["stable"],
        "created_at": "2026-01-02T03:04:05Z",
        "is_current": False,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/agents/assistant/versions/2")
        return data_response(answer)

    result = run_cli(monkeypatch, handler, ["agents", "get-version", "assistant", "2"])
    assert result.exit_code == 0, result.output
    rows = dict(line.split(maxsplit=1) for line in result.output.splitlines()[2:])
    assert {field: value.strip() for field, value in rows.items()} == {
        "version": "2",
        "tags": '["stable"]',
        "created_at": "2026-01-02T03:04:05Z",
        "is_current": "false",
        "kind": "neutral",
        "instructions": "Be brief.",
        "tools": '["docs_*"]',
    }

    raw = run_cli(monkeypatch, handler, ["agents", "get-version", "assistant", "2"], json_output=True)
    assert raw.exit_code == 0, raw.output
    assert json.loads(raw.output) == answer


#: The three verbs that send a template document, each with its route.
_DOCUMENT_VERBS = [
    (["create"], "/api/agents"),
    (["save-version", "assistant"], "/api/agents/assistant/versions"),
    (["validate"], "/api/agents/validate"),
]

_FIELDS = {
    "kind": "neutral",
    "instructions": "Be brief.",
    "tools": ["docs_*"],
    "retention_seconds": 60,
    "conversions": [{"from_format": "application/pdf", "to_format": "text/plain"}],
}


@pytest.mark.parametrize(("verb", "path"), _DOCUMENT_VERBS)
@pytest.mark.parametrize("source", ["inline", "file", "stdin"])
def test_a_document_verb_posts_the_document_from_each_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, verb: list[str], path: str, source: str
) -> None:
    seen: list[tuple[str, str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return data_response({"name": "assistant", "version": 1})

    text = json.dumps({"name": "assistant", **_FIELDS})
    file = tmp_path / "assistant.json"
    file.write_text(text)
    options = {"inline": ["--body", text], "file": ["--body-file", str(file)], "stdin": ["--body-file", "-"]}[source]
    result = run_cli(monkeypatch, handler, ["agents", *verb, *options], stdin=text if source == "stdin" else None)
    assert result.exit_code == 0, result.output
    sent = {"name": "assistant", **_FIELDS} if verb == ["create"] else _FIELDS
    assert seen == [("POST", path, sent)]


@pytest.mark.parametrize(("verb", "path"), _DOCUMENT_VERBS)
def test_a_document_verb_leaves_out_the_members_a_save_resolves_and_no_other(
    monkeypatch: pytest.MonkeyPatch, verb: list[str], path: str
) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return data_response({})

    document = {
        **_FIELDS,
        "skills": [
            {"name": "guide", "item": "writing-guide", "version": "1.2.0", "source": "place/1", "files": ["place/1/a"]},
            {"name": "own", "item": None, "version": "7", "source": "guides", "files": ["guides/a.md"]},
            "not an object",
        ],
        "kind_folders": [{"name": "docs", "item": "x", "version": "1", "source": "notes", "files": ["notes/n.md"]}],
        "kind_settings": {"files": ["kept"]},
        "version": 4,
    }
    result = run_cli(monkeypatch, handler, ["agents", *verb, "--body", json.dumps(document)])
    assert result.exit_code == 0, result.output
    assert seen["path"] == path
    assert seen["body"] == {
        **document,
        "skills": [
            {"name": "guide", "item": "writing-guide"},
            {"name": "own", "item": None, "version": "7", "source": "guides"},
            "not an object",
        ],
        "kind_folders": [{"name": "docs", "item": "x", "version": "1", "source": "notes"}],
    }


def test_a_member_that_is_no_list_is_sent_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return error_response("invalid request body", 422)

    result = run_cli(monkeypatch, handler, ["agents", "validate", "--body", '{"skills": {"files": []}}'])
    assert result.exit_code == 1
    assert seen["body"] == {"skills": {"files": []}}


@pytest.mark.parametrize(("verb", "path"), _DOCUMENT_VERBS)
@pytest.mark.parametrize(
    ("options", "words"),
    [
        ([], "give one of --body or --body-file"),
        (["--body", "{}", "--body-file", "-"], "give only one of --body or --body-file"),
    ],
)
def test_a_document_verb_takes_exactly_one_source(
    monkeypatch: pytest.MonkeyPatch, verb: list[str], path: str, options: list[str], words: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a usage error sends nothing to {path}")

    result = run_cli(monkeypatch, handler, ["agents", *verb, *options])
    assert result.exit_code == 2
    assert words in visible(result.output)


def test_agents_save_version_refuses_a_document_of_another_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a usage error sends nothing")

    document = json.dumps({"name": "helper", **_FIELDS})
    result = run_cli(monkeypatch, handler, ["agents", "save-version", "assistant", "--body", document])
    assert result.exit_code == 2
    assert "the document's name is 'helper', the agent named is 'assistant'" in visible(result.output)


@pytest.mark.parametrize(("verb", "path"), _DOCUMENT_VERBS)
def test_a_refused_document_s_text_is_printed_as_the_server_words_it(
    monkeypatch: pytest.MonkeyPatch, verb: list[str], path: str
) -> None:
    refusal = "kind neutral is not registered"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == path
        return error_response(refusal, 400)

    result = run_cli(monkeypatch, handler, ["agents", *verb, "--body", json.dumps(_FIELDS)])
    assert result.exit_code == 1
    assert refusal in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("args", "method", "path", "body"),
    [
        (["versions", "assistant"], "GET", "/api/agents/assistant/versions", None),
        (["get-version", "assistant", "2"], "GET", "/api/agents/assistant/versions/2", None),
        (
            ["set-version-tags", "assistant", "2", "--tag", "stable", "--tag", "reviewed"],
            "PUT",
            "/api/agents/assistant/versions/2/tags",
            {"tags": ["stable", "reviewed"]},
        ),
        (["set-version-tags", "assistant", "2"], "PUT", "/api/agents/assistant/versions/2/tags", {"tags": []}),
        (["rollback", "assistant", "2"], "POST", "/api/agents/assistant/rollback", {"version": 2}),
        (["rename", "assistant", "helper"], "POST", "/api/agents/assistant/rename", {"new_name": "helper"}),
        (["delete", "assistant"], "DELETE", "/api/agents/assistant", None),
        (["share", "assistant", "--with", "bob"], "POST", "/api/agents/assistant/share", {"with": ["bob"]}),
        (["unshare", "assistant"], "POST", "/api/agents/assistant/unshare", None),
        (["defaults"], "GET", "/api/agent-defaults", None),
        (["kinds"], "GET", "/api/agent-kinds", None),
        (["skills"], "GET", "/api/skills", None),
    ],
)
def test_each_template_verb_calls_its_route(
    monkeypatch: pytest.MonkeyPatch, args: list[str], method: str, path: str, body: object
) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["call"] = (request.method, request.url.path)
        seen["body"] = json.loads(request.content) if request.content else None
        return data_response({"items": [], "total": 0} if args[0] in {"kinds"} else [])

    result = run_cli(monkeypatch, handler, ["agents", *args], json_output=True)
    assert result.exit_code == 0, result.output
    assert seen["call"] == (method, path)
    assert seen["body"] == body


def test_agents_defaults_prints_the_tools_and_the_default_agent_file(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response({"tools": ["docs_*"], "instructions": "Never write a secret into the workspace."})

    result = run_cli(monkeypatch, handler, ["agents", "defaults"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "tools": ["docs_*"],
        "instructions": "Never write a secret into the workspace.",
    }


def test_agents_kinds_prints_each_kind_s_skills_path_and_signin(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(
            {
                "items": [
                    {
                        "name": "neutral",
                        "description": "The neutral kind.",
                        "capabilities": {"images": False, "structured_output": False, "custom_image": False},
                        "kind_settings_schema": {},
                        "skills_path": ".skills",
                        "signin_connector": "neutral_signin",
                    }
                ],
                "total": 1,
            }
        )

    result = run_cli(monkeypatch, handler, ["agents", "kinds"])
    assert result.exit_code == 0, result.output
    header = result.output.splitlines()[0].split()
    assert header == ["name", "description", "capabilities", "skills_path", "signin_connector"]
    assert table_cell(result.output, "description") == "The neutral kind."
    assert json.loads(table_cell(result.output, "capabilities")) == {
        "images": False,
        "structured_output": False,
        "custom_image": False,
    }
    assert table_cell(result.output, "skills_path") == ".skills"
    assert table_cell(result.output, "signin_connector") == "neutral_signin"


def test_agents_versions_prints_each_version_without_its_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(
            [
                {
                    "version": 1,
                    "body": {"kind": "neutral", "instructions": "Be brief."},
                    "tags": ["stable"],
                    "created_at": "2026-01-02T03:04:05Z",
                    "is_current": True,
                }
            ]
        )

    result = run_cli(monkeypatch, handler, ["agents", "versions", "assistant"])
    assert result.exit_code == 0, result.output
    header, _, row = result.output.splitlines()
    assert header.split() == ["version", "tags", "created_at", "is_current"]
    assert row.split() == ["1", '["stable"]', "2026-01-02T03:04:05Z", "true"]


def test_agents_skills_prints_each_installed_skill_s_name_version_and_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response([{"name": "writing-guide", "version": "1.2.0", "description": "House writing style."}])

    result = run_cli(monkeypatch, handler, ["agents", "skills"])
    assert result.exit_code == 0, result.output
    header = result.output.splitlines()[0].split()
    assert header == ["name", "version", "description"]
    for cell in ("writing-guide", "1.2.0", "House writing style."):
        assert cell in result.output


@pytest.mark.parametrize(
    ("verb", "words"),
    [
        ("list", "List the agents you may read."),
        ("get", "Show an agent's active version."),
        ("get-version", "Show one version of an agent."),
        ("create", "Create an agent from a template document."),
        ("save-version", "Save a new version of an agent."),
        ("versions", "List an agent's versions."),
        ("rollback", "Make an older version of an agent the active one."),
        ("rename", "Rename an agent that has no open session."),
        ("delete", "Delete an agent that has no open session."),
        ("set-version-tags", "Set the tags of one version of an agent."),
        ("validate", "Validate a template document without saving it."),
        ("share", "Share an agent with named principals."),
        ("unshare", "Stop sharing an agent."),
        ("defaults", "Show the deployment's default tools for an agent."),
        ("kinds", "List the installed agent kinds."),
        ("skills", "List the installed skills an agent may name."),
    ],
)
def test_each_agents_verb_s_help_opens_with_what_it_does(verb: str, words: str) -> None:
    noun = cast(click.Group, app_module.app.commands["agents"])
    assert (noun.commands[verb].help or "").split("\n\n")[0] == words


@pytest.mark.parametrize("verb", ["create", "save-version", "validate"])
def test_the_body_help_names_the_optional_members(verb: str) -> None:
    noun = cast(click.Group, app_module.app.commands["agents"])
    (body,) = [each for each in noun.commands[verb].params if each.name == "body"]
    assert (
        "optionally environment, skills, kind_folders, tools, retry, sandbox_profile, keep_running, "
        "retention_seconds, kind_settings and conversions."
    ) in (cast(click.Option, body).help or "")
