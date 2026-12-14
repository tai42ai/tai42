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
from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.sessions import template_validation, validate_agent
from tai42_skeleton.sessions.kind_reads import KindDeclarationError, read_engine_hosts

from tai42_agents.claude_code import ClaudeCodeDeclaration

pytestmark = pytest.mark.usefixtures("claude_deployment")

_KIND = cast("AgentKind", ClaudeCodeDeclaration())
_PATH = "/api/agents/validate"
_FAULT = "agent kind claude_code: these deployment settings do not hold: "
_DOUBLED = '[{"connection_id": "c-1", "env": "ACME_TOKEN"}, {"connection_id": "c-2", "env": "ACME_TOKEN"}]'
_DOUBLED_REASON = "TAI_AGENTS_CLAUDE_CONNECTIONS: env ACME_TOKEN is named twice"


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
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_CONNECTIONS", _DOUBLED)
    response = _validate(monkeypatch, bounded)
    assert (response.status_code, _body(response)) == (503, {"error": f"{_FAULT}{_DOUBLED_REASON}"})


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
