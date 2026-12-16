"""The ``claude_code`` stacks as a boot reads them: the platform's manifest model accepts each manifest, the module
its row names registers the kind, and the kind's own settings read each stack's environment."""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.registry import StagedGeneration
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.sessions import kind_registry
from tai42_skeleton.sessions.kind_registry import installed_kind

from tai42_e2e import StackConfig, StackResources
from tai42_e2e.manifests import build_claude_agent_stack, build_sandbox_local_claude_stack, build_sessions_stack
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import Variants, resolve_variants
from tai42_e2e_fixtures.sandbox_proxy import NO_PROXY_SETTING, PROXY_SETTING

pytestmark = pytest.mark.needs("no-stack")

_VARIANTS = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))

_BUILDERS = [build_claude_agent_stack, build_sandbox_local_claude_stack]

_PREFIX = "TAI_AGENTS_CLAUDE_"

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
    # As a boot does, the row's package is imported afresh into an empty registry: the process's imports and
    # registrations of earlier tests stay out of it.
    for name in [name for name in sys.modules if name == row.module or name.startswith(f"{row.module}.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(kind_registry, "_GENERATION", StagedGeneration(dict))
    with tai42_app.bound(TaiMCP(name="e2e-claude-code-stack")):
        importlib.import_module(row.module)
        settings_module = importlib.import_module(f"{row.module}.settings")
        assert installed_kind("claude_code") is not None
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


def test_the_fake_provider_s_stack_takes_an_input_s_files_on_the_redis_conversations_backend(tmp_path: Path) -> None:
    res = _res(tmp_path)
    config = build_claude_agent_stack(res, _VARIANTS)
    assert "tai42_skeleton.routers.media" in config.manifest["routers_modules"]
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
