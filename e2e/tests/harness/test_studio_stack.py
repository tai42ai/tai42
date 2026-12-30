"""The studio stack's connectors, channels, agent kinds and sandbox, as its manifest and its env declare them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from tai42_contract.manifest import Manifest

from tai42_e2e.child_env import child_path
from tai42_e2e.manifests import build_studio_stack
from tai42_e2e.manifests.connectors import (
    CONNECTOR_TYPE_MODULE,
    CONNECTORS_TYPE_MODULE,
    DOCUMENT_ORIGIN,
    OPEN_CONNECTOR,
    PAIR_CONNECTOR,
    packaged_installed_connector,
)
from tai42_e2e.manifests.sessions import SANDBOX_FAKE_MODULE
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import resolve_variants
from tai42_e2e_fixtures.sandbox_isolation import ISOLATION_SETTING
from tai42_e2e_kinds.names import FAKE_KIND_MODULE, SIGNIN_CONNECTOR, SIGNIN_KIND_MODULE

from ._resources_support import UNSERVED_URL, never_booted_resources, with_unserved_medium_stubs

pytestmark = pytest.mark.needs("no-stack")


def _config(**resources: str) -> StackConfig:
    variants = resolve_variants(HarnessSettings(backend="arq", identity="redis", storage="local"))
    served = with_unserved_medium_stubs(never_booted_resources(studio_dist_path="/tmp/e2e-studio-dist", **resources))
    return build_studio_stack(served, variants)


def test_the_manifest_reads_and_installs_each_connector_once() -> None:
    manifest = Manifest.model_validate(_config(oauth_mcp_base_url="http://127.0.0.1:9").manifest)
    ids = [each.connector.id for each in manifest.connectors]
    assert len(ids) == len(set(ids))
    assert {OPEN_CONNECTOR, PAIR_CONNECTOR, SIGNIN_CONNECTOR} <= set(ids)


def test_the_connector_of_a_discovered_sign_in_needs_the_server_it_is_discovered_at() -> None:
    assert PAIR_CONNECTOR not in [each["connector"]["id"] for each in _config().manifest["connectors"]]


@pytest.mark.parametrize("channel", ["whatsapp", "telegram"])
def test_a_vendor_channel_with_a_sign_up_page_offers_it_over_its_stand_in(channel: str) -> None:
    config = _config()
    package = f"tai42_channel_{channel}"
    installed = packaged_installed_connector(package).model_dump(mode="json", exclude_none=True)
    assert installed in config.manifest["connectors"]
    assert f"{package}.register" in config.manifest["channel_modules"]
    assert config.env[f"CHANNEL_{channel.upper()}_API_BASE_URL"] == UNSERVED_URL


def test_the_settings_each_sign_up_page_is_drawn_from_are_set() -> None:
    env = _config().env
    assert env["CHANNEL_WHATSAPP_APP_ID"]
    assert env["CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID"]
    assert env["CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN"]
    assert env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]


def test_the_redirect_allow_list_holds_an_https_origin_beside_the_stack_s_own() -> None:
    config = _config()
    assert config.origin_allowlist_env_keys == ["CONNECTORS_REDIRECT_URI_ALLOWLIST"]
    assert config.extra_allowlist_origins == [DOCUMENT_ORIGIN]


def test_the_kinds_run_over_a_sandbox_that_isolates_and_the_command_image_is_a_spec_s_to_set() -> None:
    config = _config()
    assert [row["module"] for row in config.manifest["agents"]] == [FAKE_KIND_MODULE, SIGNIN_KIND_MODULE]
    assert (config.manifest["sandbox_module"], config.env[ISOLATION_SETTING]) == (SANDBOX_FAKE_MODULE, "container")
    assert {CONNECTOR_TYPE_MODULE, CONNECTORS_TYPE_MODULE} <= set(config.manifest["lifecycle_modules"])
    assert "CONNECTORS_COMMAND_IMAGE" not in config.env


def test_the_stack_s_path_holds_the_dir_of_the_host_s_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "uv").touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert str(tmp_path) in _config().env.get("PATH", child_path()).split(os.pathsep)
