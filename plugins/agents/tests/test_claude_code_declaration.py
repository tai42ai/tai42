"""What the ``claude_code`` kind declares: its names, its engine's hosts and its environment."""

from __future__ import annotations

import json
from typing import cast

import pytest
from tai42_contract.agent_kinds import AgentKind, KindCapabilities
from tai42_contract.agent_kinds.registration import kind_registration_refusals
from tai42_contract.sandbox.models import PreparedEnvironment, PreparedEnvironmentPackages
from tai42_contract.sessions import AgentTemplate
from tai42_contract.sessions.template import TemplateEnvironment

from tai42_agents.claude_code import ClaudeCodeDeclaration
from tai42_agents.claude_code.connector import CONNECTOR
from tai42_agents.claude_code.settings import claude_code_settings
from tai42_agents.claude_code.template import ClaudeCodeKindSettings

_IMAGE = "registry.example/claude@sha256:" + "a" * 64
_OWN_IMAGE = "registry.example/own@sha256:" + "b" * 64
_FIXED_HOSTS = [
    "api.anthropic.com",
    "platform.claude.com",
    "oauth2.googleapis.com",
    "www.googleapis.com",
    "claude.googleapis.com",
    "login.microsoftonline.com",
]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", _IMAGE)
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


def _template(environment: TemplateEnvironment) -> AgentTemplate:
    return AgentTemplate(
        name="reviewer", version=1, kind="claude_code", instructions="Review.", environment=environment
    )


def _set_model_address(monkeypatch: pytest.MonkeyPatch, address: object) -> None:
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_SETTINGS", json.dumps({"env": {"ANTHROPIC_BASE_URL": address}}))
    claude_code_settings.cache_clear()


def test_the_declared_values():
    declared = ClaudeCodeDeclaration()
    assert declared.name == "claude_code"
    assert declared.capabilities == KindCapabilities(images=True, structured_output=True, custom_image=True)
    assert declared.kind_settings_schema is ClaudeCodeKindSettings
    assert declared.skills_path == ".claude/skills"
    assert declared.credential_settings == []
    assert declared.connections_setting == "TAI_AGENTS_CLAUDE_CONNECTIONS"
    assert declared.signin_connector == "claude_code"
    assert declared.signin_fallback_setting == "TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL"
    assert declared.remove is None
    assert declared.state_lifetime_seconds is None


def test_the_platforms_registration_refuses_nothing_declared():
    declared = cast("AgentKind", ClaudeCodeDeclaration())
    assert kind_registration_refusals(declared, {CONNECTOR.id}) == []


def test_the_fixed_engine_hosts():
    assert ClaudeCodeDeclaration().engine_hosts() == _FIXED_HOSTS


def test_the_engine_hosts_follow_the_deployments_model_address(monkeypatch: pytest.MonkeyPatch):
    declared = ClaudeCodeDeclaration()
    _set_model_address(monkeypatch, "https://gateway.example:8443/v1")
    assert declared.engine_hosts() == [*_FIXED_HOSTS, "gateway.example"]
    _set_model_address(monkeypatch, "http://other.example")
    assert declared.engine_hosts() == [*_FIXED_HOSTS, "other.example"]


@pytest.mark.parametrize("address", ["https://api.anthropic.com", "", None])
def test_a_model_address_that_adds_no_host(monkeypatch: pytest.MonkeyPatch, address: str | None):
    _set_model_address(monkeypatch, address)
    assert ClaudeCodeDeclaration().engine_hosts() == _FIXED_HOSTS


@pytest.mark.parametrize("address", ["gateway.example", "https://", "https://[::1", 8443])
def test_a_model_address_that_names_no_host(monkeypatch: pytest.MonkeyPatch, address: object):
    _set_model_address(monkeypatch, address)
    refusal = r"^TAI_AGENTS_CLAUDE_SETTINGS: env\.ANTHROPIC_BASE_URL is not a URL that names a host$"
    with pytest.raises(ValueError, match=refusal):
        ClaudeCodeDeclaration().engine_hosts()


def test_the_environment_of_a_template_that_asks_for_nothing():
    assert ClaudeCodeDeclaration().environment(_template(TemplateEnvironment())) == PreparedEnvironment(
        base_image=_IMAGE, home_path="/home/sandbox"
    )


def test_the_environment_of_a_template_with_packages():
    packages = PreparedEnvironmentPackages(apt=["jq"], pip=["httpx"], npm=["prettier"])
    assert ClaudeCodeDeclaration().environment(_template(TemplateEnvironment(packages=packages))) == (
        PreparedEnvironment(base_image=_IMAGE, packages=packages, home_path="/home/sandbox")
    )


def test_the_environment_of_a_template_with_its_own_image(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    packages = PreparedEnvironmentPackages(apt=["jq"])
    wanted = TemplateEnvironment(image=_OWN_IMAGE, packages=packages)
    assert ClaudeCodeDeclaration().environment(_template(wanted)) == PreparedEnvironment(
        base_image=_OWN_IMAGE, packages=packages, home_path="/home/sandbox"
    )


def test_what_needs_the_deployments_settings_raises_where_they_do_not_hold(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    refusal = "^agent kind claude_code: these deployment settings do not hold: TAI_AGENTS_CLAUDE_BASE_IMAGE$"
    with pytest.raises(RuntimeError, match=refusal):
        ClaudeCodeDeclaration().engine_hosts()
    with pytest.raises(RuntimeError, match=refusal):
        ClaudeCodeDeclaration().environment(_template(TemplateEnvironment()))
