"""The ``claude_code`` stacks as a boot reads them: the platform's manifest model accepts each manifest, the module
its row names registers the kind, and the settings' own readers accept each stack's environment, a real leg's
credential among it. No stack boots, and no credential here is real."""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.registry import StagedGeneration
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.sessions import kind_registry
from tai42_skeleton.sessions.kind_registry import installed_kind
from tai42_skeleton.sessions.signin_fallback import signin_fallback_value

from tai42_e2e import StackConfig, StackResources
from tai42_e2e.manifests import (
    CLAUDE_GATEWAY_MODEL,
    build_claude_agent_stack,
    build_claude_docker_stack,
    build_claude_gateway_stack,
    build_sandbox_local_claude_stack,
    build_sessions_stack,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import Variants, resolve_variants
from tai42_e2e_fixtures.sandbox_proxy import NO_PROXY_SETTING, PROXY_SETTING

pytestmark = pytest.mark.needs("no-stack")

_VARIANTS = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))

_BUILDERS = [build_claude_agent_stack, build_sandbox_local_claude_stack]

_PREFIX = "TAI_AGENTS_CLAUDE_"
_CREDENTIAL = f"{_PREFIX}DEPLOYMENT_CREDENTIAL"

_IMAGE = f"registry.example/acme/engine@sha256:{'a' * 64}"

#: The compose file's sandbox engine as compose resolves its profile.
_ENGINE = {
    "image": f"registry.example/engine@sha256:{'b' * 64}",
    "ports": [{"host_ip": "127.0.0.1", "published": "2376"}],
    "volumes": [{"source": "/certs-of-the-engine"}],
}


@pytest.fixture(autouse=True)
def mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every seam is a mock until a test selects one, and the host's own settings are out of the way."""
    for variable in (
        "TAI_E2E_REAL",
        "TAI_E2E_CLAUDE_BASE_IMAGE",
        "TAI_E2E_SANDBOX_LOCAL_BASE_PATH",
    ):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def anthropic(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Anthropic legs are selected, on a made-up key."""
    monkeypatch.setenv("TAI_E2E_REAL", "claude_agent")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up-anthropic")


def _credential(config: StackConfig) -> tuple[str, dict[str, str]]:
    """The way and the fields of the stack's credential, as the platform reads the setting."""
    (installed,) = [c for c in Manifest.model_validate(config.manifest).connectors if c.item == "claude_code"]
    value = signin_fallback_value(_CREDENTIAL, installed.connector, config.env[_CREDENTIAL])
    return value.way, value.fields


def _placed(config: StackConfig, prefix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the stack's settings under ``prefix`` in this process's environment."""
    for key, value in config.env.items():
        if key.startswith(prefix):
            monkeypatch.setenv(key, value)


def _imported_as_a_boot_does(package: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, ModuleType]:
    """Import the kind's ``package`` afresh into an empty registry under a bound app, as a boot does.

    The process's imports and registrations of earlier tests stay out of it; returns its ``settings`` and
    ``template`` modules.
    """
    for name in [name for name in sys.modules if name == package or name.startswith(f"{package}.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(kind_registry, "_GENERATION", StagedGeneration(dict))
    with tai42_app.bound(TaiMCP(name="e2e-claude-code-stack")):
        importlib.import_module(package)
        modules = {name: importlib.import_module(f"{package}.{name}") for name in ("settings", "template")}
        assert installed_kind("claude_code") is not None
    return modules


#: The scripted model server's root a stack is allocated with.
_MODEL_SERVER = "http://127.0.0.1:8123"

#: The refusing proxy a stack is allocated with.
_REFUSING_PROXY = "http://127.0.0.1:8124"


def _res(storage_root: Path) -> StackResources:
    return StackResources(
        redis_idx=1,
        redis_url="redis://127.0.0.1:6379/1",
        probe_redis_url="redis://127.0.0.1:6379/0",
        pg_host="127.0.0.1",
        pg_port=5432,
        pg_user="postgres",
        pg_password="postgres",
        pg_db="tai42_e2e_probe",
        storage_root=str(storage_root),
        anthropic_base_url=_MODEL_SERVER,
        refusing_proxy_url=_REFUSING_PROXY,
    )


@pytest.mark.parametrize("builder", _BUILDERS)
def test_the_stack_installs_the_kind_with_its_connector_and_an_image_its_settings_accept(
    builder: Callable[[StackResources, Variants], StackConfig], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = builder(_res(tmp_path), _VARIANTS)
    manifest = Manifest.model_validate(config.manifest)
    (connector,) = [entry for entry in manifest.connectors if entry.item == "claude_code"]
    assert connector.connector.id == "claude_code"
    (row,) = [entry for entry in manifest.agents if entry.module == "tai42_agents.claude_code"]
    settings_module = _imported_as_a_boot_does(row.module, monkeypatch)["settings"]
    kind_env = {key: value for key, value in config.env.items() if key.startswith(_PREFIX)}
    assert set(kind_env) <= {f"{_PREFIX}BASE_IMAGE", f"{_PREFIX}SETTINGS"}
    for key, value in kind_env.items():
        monkeypatch.setenv(key, value)
    settings = settings_module.ClaudeCodeSettings()
    assert settings.base_image == kind_env[f"{_PREFIX}BASE_IMAGE"]


def test_the_fake_provider_s_stack_runs_the_engine_itself_against_the_scripted_model_server(tmp_path: Path) -> None:
    res = _res(tmp_path)
    config = build_claude_agent_stack(res, _VARIANTS)
    assert config.manifest["sandbox_module"] == build_sessions_stack(res, _VARIANTS).manifest["sandbox_module"]
    assert json.loads(config.env[f"{_PREFIX}SETTINGS"]) == {"env": {"ANTHROPIC_BASE_URL": _MODEL_SERVER}}
    assert f"{_PREFIX}DEPLOYMENT_CREDENTIAL" not in config.env


def test_the_fake_provider_s_stack_runs_every_command_behind_the_refusing_proxy_its_loopback_hosts_exempted(
    tmp_path: Path,
) -> None:
    config = build_claude_agent_stack(_res(tmp_path), _VARIANTS)
    assert config.env[PROXY_SETTING] == _REFUSING_PROXY
    assert config.env[NO_PROXY_SETTING].split(",") == ["127.0.0.1", "localhost"]


def test_the_fake_provider_s_stack_answers_the_kind_s_hosts_after_the_sign_in_kind_s(tmp_path: Path) -> None:
    res = _res(tmp_path)
    assert build_claude_agent_stack(res, _VARIANTS).manifest["lifecycle_modules"] == [
        *build_sessions_stack(res, _VARIANTS).manifest["lifecycle_modules"],
        "tai42_e2e_fixtures.claude_code_hosts_resolving",
    ]


def test_the_fake_provider_s_stack_refuses_resources_without_the_refusing_proxy(tmp_path: Path) -> None:
    res = replace(_res(tmp_path), refusing_proxy_url=None)
    with pytest.raises(RuntimeError, match="refusing_proxy_url"):
        build_claude_agent_stack(res, _VARIANTS)


def test_the_fake_provider_s_stack_takes_files_and_routes_on_the_redis_conversations_backend(tmp_path: Path) -> None:
    res = _res(tmp_path)
    config = build_claude_agent_stack(res, _VARIANTS)
    assert {"tai42_skeleton.routers.media", "tai42_skeleton.routers.conversations"} <= {
        *config.manifest["routers_modules"]
    }
    assert config.env["CONVERSATIONS_REDIS_URL"] == res.redis_url
    assert config.env["CONVERSATIONS_PREFIX"] == f"{res.bus_namespace}:conversations"


def test_the_fake_provider_s_stack_refuses_resources_without_the_model_server(tmp_path: Path) -> None:
    res = replace(_res(tmp_path), anthropic_base_url=None)
    with pytest.raises(RuntimeError, match="anthropic_base_url"):
        build_claude_agent_stack(res, _VARIANTS)


def test_the_local_provider_s_stack_runs_the_engine_itself_under_the_policy_the_provider_satisfies(
    tmp_path: Path,
) -> None:
    config = build_sandbox_local_claude_stack(_res(tmp_path), _VARIANTS)
    assert config.manifest["sandbox_module"] == "tai42_sandbox_local.provider"
    assert config.env["SANDBOX_LOCAL_ROOT"] == str(tmp_path / "sandbox-local")
    assert config.env["TAI_MCP_SANDBOX_ISOLATION"] == "none"
    assert config.env["TAI_MCP_SANDBOX_EGRESS"] == "egress"
    assert config.env["SANDBOX_LOCAL_BASE_PATH"] == HarnessSettings().sandbox_local_base_path


@pytest.mark.usefixtures("anthropic")
@pytest.mark.parametrize("builder", _BUILDERS)
def test_a_real_leg_s_stack_sends_the_model_calls_to_anthropic_on_the_anthropic_key(
    builder: Callable[[StackResources, Variants], StackConfig], tmp_path: Path
) -> None:
    config = builder(_res(tmp_path), _VARIANTS)
    assert f"{_PREFIX}SETTINGS" not in config.env
    assert PROXY_SETTING not in config.env
    assert _credential(config) == ("api_key", {"anthropic_api_key": "made-up-anthropic"})


def test_the_gateway_s_stack_sends_the_model_calls_to_the_gateway_on_its_bearer_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_E2E_REAL", "claude_gateway")
    monkeypatch.setenv("OPENROUTER_API_KEY", "made-up-gateway")
    res = _res(tmp_path)
    config = build_claude_gateway_stack(res, _VARIANTS)
    assert config.manifest["sandbox_module"] == build_sessions_stack(res, _VARIANTS).manifest["sandbox_module"]
    assert _credential(config) == ("auth_token", {"anthropic_auth_token": "made-up-gateway"})
    _placed(config, _PREFIX, monkeypatch)
    modules = _imported_as_a_boot_does("tai42_agents.claude_code", monkeypatch)
    settings = modules["settings"].ClaudeCodeSettings()
    assert settings.settings == {"env": {"ANTHROPIC_BASE_URL": "https://openrouter.ai/api"}}
    assert settings.model_service_host == "openrouter.ai"
    template = modules["template"]
    assert template.ClaudeCodeKindSettings.model_validate({"model": CLAUDE_GATEWAY_MODEL}).model == CLAUDE_GATEWAY_MODEL


@pytest.mark.usefixtures("anthropic")
def test_the_docker_provider_s_stack_runs_the_published_image_on_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_E2E_CLAUDE_BASE_IMAGE", _IMAGE)
    profile = {"services": {"sandbox-engine": _ENGINE}}
    monkeypatch.setattr("tai42_e2e.manifests.sandbox.sandbox_profile", lambda: profile)
    config = build_claude_docker_stack(_res(tmp_path), _VARIANTS)
    manifest = Manifest.model_validate(config.manifest)
    assert manifest.sandbox_module == "tai42_sandbox_docker.provider"
    assert "tai42_skeleton.routers.limits" in config.manifest["routers_modules"]
    assert _credential(config) == ("api_key", {"anthropic_api_key": "made-up-anthropic"})
    assert config.env[f"{_PREFIX}BASE_IMAGE"] == _IMAGE
    _placed(config, "SANDBOX_DOCKER_", monkeypatch)
    with tai42_app.bound(TaiMCP(name="e2e-claude-code-docker-stack")):
        settings = importlib.import_module("tai42_sandbox_docker.settings").DockerSandboxSettings()
    assert settings.host == "tcp://127.0.0.1:2376"
    assert settings.netfilter_image == _ENGINE["image"]
    assert (settings.tls_cert_path, settings.tls_key_path, settings.tls_ca_path) == (
        "/certs-of-the-engine/cert.pem",
        "/certs-of-the-engine/key.pem",
        "/certs-of-the-engine/ca.pem",
    )


def test_the_docker_provider_s_stack_refuses_to_build_without_its_image(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError) as raised:
        build_claude_docker_stack(_res(tmp_path), _VARIANTS)
    assert str(raised.value) == (
        "build_claude_docker_stack requires TAI_E2E_CLAUDE_BASE_IMAGE, the engine's published image as "
        "<name>@sha256:<digest>"
    )
