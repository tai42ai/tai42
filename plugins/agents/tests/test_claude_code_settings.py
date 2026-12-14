"""The ``claude_code`` deployment settings: each default, each refusal's text, and the descriptor's list of them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from tai42_contract.plugins import PluginItemKind, PluginSpec
from tai42_kit.settings import registered_settings

from tai42_agents.claude_code.settings import (
    CONNECTIONS_SETTING,
    SIGNIN_FALLBACK_SETTING,
    ClaudeCodeSettings,
    SharedConnection,
    claude_code_settings,
    deployment_settings,
)

_IMAGE = "registry.example/claude@sha256:" + "a" * 64
_SPEC_FILE = Path(__file__).resolve().parent.parent / "tai-plugin.yml"


@pytest.fixture(autouse=True)
def _base_image(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_BASE_IMAGE", _IMAGE)
    claude_code_settings.cache_clear()
    yield
    claude_code_settings.cache_clear()


def _refusal(monkeypatch: pytest.MonkeyPatch, setting: str, value: str) -> str:
    """The text ``ValueError`` carries for ``setting`` set to ``value``."""
    monkeypatch.setenv(f"TAI_AGENTS_CLAUDE_{setting}", value)
    with pytest.raises(ValidationError) as caught:
        claude_code_settings()
    (error,) = caught.value.errors()
    assert error["loc"] == (setting.lower(),)
    return error["msg"].removeprefix("Value error, ")


def _connections(*names: str) -> str:
    """The ``CONNECTIONS`` value with one entry per variable name."""
    return json.dumps([{"connection_id": f"c-{index}", "env": name} for index, name in enumerate(names)])


def test_the_defaults():
    assert claude_code_settings().model_dump() == {
        "base_image": _IMAGE,
        "deployment_credential": None,
        "connections": [],
        "model": None,
        "max_turns": 100,
        "max_budget_usd": None,
        "turn_timeout_seconds": 3600,
        "exec_timeout_seconds": 60,
        "lock_wait_interval_seconds": 0.2,
        "frame_max_bytes": 262144,
        "exec_output_bytes": 786432,
        "settings": None,
        "sdk_buffer_bytes": 1048576,
        "log_tail_lines": 20,
    }


def test_the_values_the_environment_sets(monkeypatch: pytest.MonkeyPatch):
    credential = json.dumps({"way": "api_key", "fields": {"anthropic_api_key": "k"}})
    values = {
        "DEPLOYMENT_CREDENTIAL": credential,
        "CONNECTIONS": _connections("ACME_TOKEN", "OTHER_TOKEN"),
        "MODEL": "a-model",
        "MAX_BUDGET_USD": "2.5",
        "SETTINGS": '{"env": {"ANTHROPIC_BASE_URL": "https://gateway.example"}}',
    }
    for setting, value in values.items():
        monkeypatch.setenv(f"TAI_AGENTS_CLAUDE_{setting}", value)
    settings = claude_code_settings()
    assert settings.deployment_credential is not None
    assert settings.deployment_credential.get_secret_value() == credential
    assert credential not in repr(settings)
    assert settings.connections == [
        SharedConnection(connection_id="c-0", env="ACME_TOKEN"),
        SharedConnection(connection_id="c-1", env="OTHER_TOKEN"),
    ]
    assert settings.model == "a-model"
    assert settings.max_budget_usd == 2.5
    assert settings.settings == {"env": {"ANTHROPIC_BASE_URL": "https://gateway.example"}}


def test_the_base_image_is_required(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    with pytest.raises(ValidationError) as caught:
        claude_code_settings()
    assert [(error["loc"], error["type"]) for error in caught.value.errors()] == [(("base_image",), "missing")]


@pytest.mark.parametrize(
    "image",
    [
        "registry.example/claude:latest",
        "registry.example/claude@sha256:" + "a" * 63,
        "registry.example/claude@sha256:" + "A" * 64,
        "@sha256:" + "a" * 64,
    ],
)
def test_a_base_image_not_named_by_digest_is_refused(monkeypatch: pytest.MonkeyPatch, image: str):
    assert _refusal(monkeypatch, "BASE_IMAGE", image) == (
        f"claude_code base image must be a digest reference '<name>@sha256:<64 hex>', not a bare tag: {image}"
    )


def test_a_variable_two_connections_name_is_refused(monkeypatch: pytest.MonkeyPatch):
    assert _refusal(monkeypatch, "CONNECTIONS", _connections("ACME_TOKEN", "OTHER_TOKEN", "ACME_TOKEN")) == (
        "TAI_AGENTS_CLAUDE_CONNECTIONS: env ACME_TOKEN is named twice"
    )


@pytest.mark.parametrize(
    "name", ["ANTHROPIC_API_KEY", "AWS_REGION", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH"]
)
def test_a_connection_under_a_variable_of_a_sign_in_way_is_refused(monkeypatch: pytest.MonkeyPatch, name: str):
    assert _refusal(monkeypatch, "CONNECTIONS", _connections(name)) == (
        f"TAI_AGENTS_CLAUDE_CONNECTIONS: env {name} is a variable of the engine's sign-in way; "
        "a turn runs under one way"
    )


def test_every_refused_connection_variable_has_its_line(monkeypatch: pytest.MonkeyPatch):
    value = _connections("ACME_TOKEN", "AWS_REGION", "ACME_TOKEN")
    assert _refusal(monkeypatch, "CONNECTIONS", value).splitlines() == [
        "TAI_AGENTS_CLAUDE_CONNECTIONS: env ACME_TOKEN is named twice",
        "TAI_AGENTS_CLAUDE_CONNECTIONS: env AWS_REGION is a variable of the engine's sign-in way; "
        "a turn runs under one way",
    ]


@pytest.mark.parametrize(
    ("entry", "location", "kind"),
    [
        ("c-1", (), "model_type"),
        ({"connection_id": "c-1"}, ("env",), "missing"),
        ({"env": "ACME_TOKEN"}, ("connection_id",), "missing"),
        ({"connection_id": "", "env": "ACME_TOKEN"}, ("connection_id",), "string_too_short"),
        ({"connection_id": "c-1", "env": "acme/token"}, ("env",), "string_pattern_mismatch"),
        ({"connection_id": "c-1", "env": "ACME_TOKEN", "other": 1}, ("other",), "extra_forbidden"),
    ],
)
def test_a_connection_entry_of_another_shape_is_refused(
    monkeypatch: pytest.MonkeyPatch, entry: Any, location: tuple[str, ...], kind: str
):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_CONNECTIONS", json.dumps([entry]))
    with pytest.raises(ValidationError) as caught:
        claude_code_settings()
    assert [(error["loc"], error["type"]) for error in caught.value.errors()] == [(("connections", 0, *location), kind)]


@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        (
            {"env": {"ANTHROPIC_API_KEY": "k"}},
            "env.ANTHROPIC_API_KEY: a model credential variable; a turn runs under one model credential",
        ),
        (
            {"env": {"ANTHROPIC_BEDROCK_BASE_URL": "https://gateway.example"}},
            "env.ANTHROPIC_BEDROCK_BASE_URL: a field of the credential's way; the way carries it, never a setting",
        ),
        (
            {"env": {"CLAUDE_CODE_USE_MANTLE": "1"}},
            "env.CLAUDE_CODE_USE_MANTLE: the provider is the credential's way; connect with one of these ways "
            'instead: "Amazon Bedrock Mantle with AWS access keys", "Amazon Bedrock Mantle through a gateway"',
        ),
        (
            {"env": {"CLAUDE_CODE_SKIP_VERTEX_AUTH": "1"}},
            "env.CLAUDE_CODE_SKIP_VERTEX_AUTH: the provider is the credential's way; connect with one of these ways "
            'instead: "Google Cloud Agent Platform through a gateway"',
        ),
        (
            {"apiKeyHelper": "/bin/key"},
            "apiKeyHelper: apiKeyHelper is a second model credential; a turn runs under one",
        ),
    ],
)
def test_a_settings_object_with_a_second_credential_or_provider_is_refused(
    monkeypatch: pytest.MonkeyPatch, settings: dict[str, Any], refusal: str
):
    assert _refusal(monkeypatch, "SETTINGS", json.dumps(settings)) == f"TAI_AGENTS_CLAUDE_SETTINGS: {refusal}"


def test_every_refused_entry_of_a_settings_object_has_its_line(monkeypatch: pytest.MonkeyPatch):
    value = json.dumps({"env": {"AWS_REGION": "us-east-1"}, "gcpAuthRefresh": "/bin/refresh"})
    assert _refusal(monkeypatch, "SETTINGS", value).splitlines() == [
        "TAI_AGENTS_CLAUDE_SETTINGS: env.AWS_REGION: a field of the credential's way; the way carries it, "
        "never a setting",
        "TAI_AGENTS_CLAUDE_SETTINGS: gcpAuthRefresh: gcpAuthRefresh is a second model credential; "
        "a turn runs under one",
    ]


@pytest.mark.parametrize(
    "setting",
    [
        "MAX_TURNS",
        "MAX_BUDGET_USD",
        "TURN_TIMEOUT_SECONDS",
        "EXEC_TIMEOUT_SECONDS",
        "LOCK_WAIT_INTERVAL_SECONDS",
        "FRAME_MAX_BYTES",
        "EXEC_OUTPUT_BYTES",
        "SDK_BUFFER_BYTES",
        "LOG_TAIL_LINES",
    ],
)
def test_a_bound_of_zero_is_refused(monkeypatch: pytest.MonkeyPatch, setting: str):
    assert _refusal(monkeypatch, setting, "0") == "Input should be greater than 0"


@pytest.mark.parametrize("setting", ["MAX_BUDGET_USD", "LOCK_WAIT_INTERVAL_SECONDS"])
def test_a_bound_that_is_not_finite_is_refused(monkeypatch: pytest.MonkeyPatch, setting: str):
    assert _refusal(monkeypatch, setting, "inf") == "Input should be a finite number"


def test_the_descriptor_lists_the_settings_the_group_reads():
    (group,) = [info for info in registered_settings() if info.qualname.endswith(f".{ClaudeCodeSettings.__name__}")]
    assert group.reload_class == "hot"
    assert {field.reload_class for field in group.fields} == {"hot"}
    spec = PluginSpec.model_validate(yaml.safe_load(_SPEC_FILE.read_text(encoding="utf-8")))
    (item,) = [item for item in spec.provides if item.kind is PluginItemKind.AGENT_KIND]
    assert [setting.key for setting in item.settings] == [field.env_var for field in group.fields]
    assert [setting.key for setting in item.settings if setting.secret] == [SIGNIN_FALLBACK_SETTING]
    assert [field.env_var for field in group.fields if field.secret] == [SIGNIN_FALLBACK_SETTING]
    assert CONNECTIONS_SETTING in {setting.key for setting in item.settings}


def test_the_deployments_settings_as_they_read():
    assert deployment_settings() is claude_code_settings()


def test_settings_that_do_not_hold_are_named_without_their_values(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TAI_AGENTS_CLAUDE_BASE_IMAGE")
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_SETTINGS", '{"env": {"ANTHROPIC_API_KEY": "a-secret-value"}}')
    with pytest.raises(RuntimeError) as caught:
        deployment_settings()
    assert str(caught.value) == (
        "agent kind claude_code: these deployment settings do not hold: TAI_AGENTS_CLAUDE_BASE_IMAGE, "
        "TAI_AGENTS_CLAUDE_SETTINGS"
    )


def test_a_setting_that_is_no_json_is_named_without_its_value(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_AGENTS_CLAUDE_CONNECTIONS", "a-secret-value")
    with pytest.raises(RuntimeError) as caught:
        deployment_settings()
    assert str(caught.value) == (
        'agent kind claude_code: the deployment settings do not read: error parsing value for field "connections" '
        'from source "EnvSettingsSource"'
    )
