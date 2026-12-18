"""``tai agents`` command group exercised against a fake ``/api/*`` server."""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, run_cli


def test_agents_list_prints_the_one_list_of_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/agents")
        return data_response(
            {
                "items": [
                    {
                        "name": "assistant",
                        "kind": "neutral",
                        "version": 3,
                        "owner": "alice",
                        "visibility": "shared",
                        "shared_with": "*",
                        "enabled": True,
                    }
                ],
                "total": 1,
            }
        )

    result = run_cli(monkeypatch, handler, ["agents", "list"])
    assert result.exit_code == 0, result.output
    for column in ("assistant", "neutral", "alice", "shared"):
        assert column in result.output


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


def test_agents_create_posts_the_template_with_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/agents")
        seen["body"] = json.loads(request.content)
        return data_response({"name": "assistant", "version": 1})

    template = '{"kind": "neutral", "instructions": "Be brief.", "tools": ["docs_*"]}'
    result = run_cli(monkeypatch, handler, ["agents", "create", "assistant", "--template", template])
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"kind": "neutral", "instructions": "Be brief.", "tools": ["docs_*"], "name": "assistant"}


def test_agents_create_reads_the_template_from_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return data_response({"name": "assistant", "version": 1})

    result = run_cli(
        monkeypatch,
        handler,
        ["agents", "create", "assistant", "--template-file", "-"],
        stdin='{"kind": "neutral", "instructions": ""}',
    )
    assert result.exit_code == 0, result.output
    assert seen["body"] == {"kind": "neutral", "instructions": "", "name": "assistant"}


def test_agents_create_needs_a_template(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, lambda request: data_response({}), ["agents", "create", "assistant"])
    assert result.exit_code != 0
    assert "give one of --template or --template-file" in result.output


@pytest.mark.parametrize(
    ("args", "method", "path", "body"),
    [
        (["versions", "assistant"], "GET", "/api/agents/assistant/versions", None),
        (["rollback", "assistant", "2"], "POST", "/api/agents/assistant/rollback", {"version": 2}),
        (["rename", "assistant", "helper"], "POST", "/api/agents/assistant/rename", {"new_name": "helper"}),
        (["delete", "assistant"], "DELETE", "/api/agents/assistant", None),
        (["share", "assistant", "--everyone"], "POST", "/api/agents/assistant/share", {"with": "*"}),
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
    for column in ("neutral", ".skills", "neutral_signin"):
        assert column in result.output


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


def test_agents_skills_help_says_what_it_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, lambda request: data_response([]), ["agents", "skills", "--help"])
    assert result.exit_code == 0, result.output
    assert "List the installed skills an agent may name." in result.output


def _agent_sse(request: httpx.Request) -> httpx.Response:
    body = 'data: {"type":"done"}\n\n'
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
