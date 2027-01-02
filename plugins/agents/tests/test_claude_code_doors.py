"""What a person and the server's log are told of the ``claude_code`` deployment settings, at the platform's doors."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.agent_kinds import AgentKind
from tai42_skeleton.app.error_envelope import install_error_handlers
from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.sessions import template_validation, validate_agent
from tai42_skeleton.sessions.connection_entries import connection_entries_of
from tai42_skeleton.sessions.kind_reads import KindDeclarationError, read_engine_hosts

from tai42_agents.claude_code import ClaudeCodeDeclaration
from tai42_agents.claude_code.settings import ClaudeConnectionEntry

pytestmark = pytest.mark.usefixtures("claude_deployment")

_KIND = cast("AgentKind", ClaudeCodeDeclaration())
_PATH = "/api/agents/validate"
_FAULT = "agent kind claude_code: these deployment settings do not hold: "
_HELPER = '{"apiKeyHelper": "print-a-key"}'
_HELPER_REASON = (
    "TAI_AGENTS_CLAUDE_SETTINGS: apiKeyHelper: apiKeyHelper is a second model credential; a turn runs under one"
)


def _validate(monkeypatch: pytest.MonkeyPatch, kind_settings: dict[str, Any]) -> Response:
    """The platform's answer to a template draft with ``kind_settings``, its error handlers installed."""
    monkeypatch.setattr(template_validation, "installed_kind", lambda name: SimpleNamespace(kind=_KIND))
    surface = SimpleNamespace(custom_route=lambda path, **declared: lambda handler: handler)
    handler = register_operation_route(
        SimpleNamespace(http=surface), operation_metadata_of(validate_agent), path=_PATH, method="POST", door="agents"
    )
    app = Starlette(routes=[Route(_PATH, handler, methods=["POST"])])
    install_error_handlers(app)
    draft = {"kind": "claude_code", "instructions": "Review.", "kind_settings": kind_settings}
    return cast("Response", TestClient(app, raise_server_exceptions=False).post(_PATH, json=draft))


def _body(response: Response) -> Any:
    return json.loads(cast("Any", response).content)


@pytest.mark.parametrize("key", ["k-12345678", "k-" + "0123456789" * 6])
def test_the_deployments_credential_never_reaches_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, key: str
):
    credential = json.dumps({"way": "api_key", "fields": {"anthropic_api_key": key}})
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL", credential)
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    response = _validate(monkeypatch, {"max_turns": 1})
    assert key[-8:] not in caplog.text
    assert (response.status_code, _body(response)) == (
        503,
        {"error": f"{_FAULT}TAI_AGENTS_CLAUDE_BASE_IMAGE: Field required"},
    )


@pytest.mark.parametrize("bounded", [{"max_turns": 1}, {"max_budget_usd": 1}])
def test_a_save_that_needs_a_bound_is_told_which_setting_is_at_fault_and_why(
    monkeypatch: pytest.MonkeyPatch, bounded: dict[str, Any]
):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_SETTINGS", _HELPER)
    response = _validate(monkeypatch, bounded)
    assert (response.status_code, _body(response)) == (503, {"error": f"{_FAULT}{_HELPER_REASON}"})


def test_a_save_over_a_bound_is_a_refusal_of_the_template(monkeypatch: pytest.MonkeyPatch):
    response = _validate(monkeypatch, {"max_turns": 101})
    assert (response.status_code, _body(response)) == (
        400,
        {
            "error": "kind_settings is not valid for kind claude_code: kind_settings.max_turns 101 is above the "
            "deployment bound TAI_AGENTS_CLAUDE_MAX_TURNS (100)",
            "field": "kind_settings",
        },
    )


def test_a_session_open_is_told_why_a_setting_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_SETTINGS", '{"env": {"CLAUDE_CODE_SKIP_VERTEX_AUTH": "1"}}')
    with pytest.raises(KindDeclarationError) as caught:
        read_engine_hosts(_KIND)
    assert str(caught.value) == (
        f"agent kind claude_code declares no valid engine hosts: {_FAULT}TAI_AGENTS_CLAUDE_SETTINGS: "
        "env.CLAUDE_CODE_SKIP_VERTEX_AUTH: the provider is the credential's way; connect with one of these ways "
        'instead: "Google Cloud Agent Platform through a gateway"'
    )


def _connections(*names: str) -> str:
    """A ``TAI_AGENTS_CLAUDE_CONNECTIONS`` value with one entry per variable name."""
    return json.dumps([{"connection_id": f"c-{index}", "env": name} for index, name in enumerate(names)])


def _connections_refusal(raw: str) -> str:
    """What the platform tells of ``raw`` as the kind's connections setting, at its write and at each resolution."""
    declaration = _KIND.connections_setting
    assert declaration is not None
    with pytest.raises(ValueError, match=r"^TAI_AGENTS_CLAUDE_CONNECTIONS: ") as caught:
        connection_entries_of(declaration, raw)
    return str(caught.value)


def test_the_platform_hands_the_connections_as_the_kinds_entries():
    declaration = _KIND.connections_setting
    assert declaration is not None
    assert list(connection_entries_of(declaration, _connections("ACME_TOKEN", "OTHER_TOKEN"))) == [
        ClaudeConnectionEntry(connection_id="c-0", env="ACME_TOKEN"),
        ClaudeConnectionEntry(connection_id="c-1", env="OTHER_TOKEN"),
    ]
    assert list(connection_entries_of(declaration, "[]")) == []


def test_a_variable_two_connections_name_is_refused():
    assert _connections_refusal(_connections("ACME_TOKEN", "OTHER_TOKEN", "ACME_TOKEN")) == (
        "TAI_AGENTS_CLAUDE_CONNECTIONS: env ACME_TOKEN is named twice"
    )


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY",
        "AWS_PROFILE",
        "AWS_REGION",
        "CLAUDE_CODE_SIMPLE",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        "GOOGLE_CLOUD_PROJECT",
    ],
)
def test_a_connection_under_a_credential_or_provider_variable_is_refused(name: str):
    assert _connections_refusal(_connections(name)) == (
        f"TAI_AGENTS_CLAUDE_CONNECTIONS: env {name} decides the engine's credential or provider; "
        "a turn takes those from its sign-in alone"
    )


def test_every_refused_connection_variable_is_told():
    assert _connections_refusal(_connections("ACME_TOKEN", "AWS_REGION", "ACME_TOKEN")) == (
        "TAI_AGENTS_CLAUDE_CONNECTIONS: env ACME_TOKEN is named twice; "
        "env AWS_REGION decides the engine's credential or provider; "
        "a turn takes those from its sign-in alone"
    )


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        ('["c-1"]', "0: Input should be an object"),
        ('[{"connection_id": "c-1"}]', "0.env: Field required"),
        ('[{"env": "ACME_TOKEN"}]', "0.connection_id: Field required"),
        ('[{"connection_id": "", "env": "ACME_TOKEN"}]', "0.connection_id: String should have at least 1 character"),
        (
            '[{"connection_id": "c-1", "env": "acme/token"}]',
            "0.env: String should match pattern '^[A-Za-z_][A-Za-z0-9_]*$'",
        ),
        ('[{"connection_id": "c-1", "env": "ACME_TOKEN", "other": 1}]', "0: Extra inputs are not permitted"),
        ('{"c-1": "ACME_TOKEN"}', "Input should be a valid array"),
    ],
)
def test_a_connections_value_of_another_shape_is_refused(value: str, refusal: str):
    assert _connections_refusal(value) == f"TAI_AGENTS_CLAUDE_CONNECTIONS: {refusal}"
