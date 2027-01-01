"""The migrate the installer starts finds a just-installed plugin's chain from its packaged spec, import-free.

The child is the environment's own ``tai db migrate``, started as the installer starts it. The
distribution is a real on-disk install in a scratch site directory the deployment's
``PYTHONPATH`` names, and no database is configured, so the child resolves the chain and names
its component as off instead of applying it.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest
from tai42_contract.plugins import PluginSpec
from tai42_kit.plugins import parse_plugin_spec
from tests._deployment_env import env_cleared_of, recapture_deployment_env
from tests._fakes.plugin_environment_dists import write_dist_info

from tai42_skeleton.db import SkippedChain
from tai42_skeleton.db.discovery import chain_skip_message
from tai42_skeleton.marketplace import installer_base as installer_base_module
from tai42_skeleton.marketplace.errors import PluginMigrationError
from tai42_skeleton.marketplace.installer import Installer

from ..db import _chain_plugin

_RAISING_INIT = "raise RuntimeError('resolving the chain must never import the plugin')\n"
_SPEC_TEXT = _chain_plugin.spec_yaml(migrations_component=None)
_FOUND = chain_skip_message(SkippedChain(_chain_plugin.DIST, unconfigured_database="default"))


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An empty site directory on the path of a deployment with no database, no plugins directory and no manifest."""
    site = tmp_path / "site"
    site.mkdir()
    with env_cleared_of(monkeypatch, ("TAI_DATABASE_", "TAI_DB_BINDING_", "TAI_PLUGINS_")):
        monkeypatch.setenv("TAI_MANIFEST_PATH", str(tmp_path / "manifest.yml"))
        monkeypatch.setenv("PYTHONPATH", str(site))
        recapture_deployment_env()
    return site


def _registry_spec() -> PluginSpec:
    return parse_plugin_spec(_SPEC_TEXT.encode(), source="registry")


@pytest.mark.parametrize("second_top_level", [None, "tai42_chainprobe_helpers"])
async def test_the_migrate_finds_the_chain_without_importing_the_plugin(
    site: Path, caplog: pytest.LogCaptureFixture, second_top_level: str | None
) -> None:
    _chain_plugin.lay_out(site, spec_text=_SPEC_TEXT, init_body=_RAISING_INIT, second_top_level=second_top_level)

    with caplog.at_level(logging.INFO, logger=installer_base_module.__name__):
        await Installer()._run_plugin_migrations(_registry_spec())

    assert _FOUND in caplog.text
    assert _chain_plugin.TOP_LEVEL not in sys.modules


async def test_a_package_shipping_no_spec_is_not_refused(site: Path, caplog: pytest.LogCaptureFixture) -> None:
    write_dist_info(site, _chain_plugin.DIST, "1.0.0", recorded=[f"{_chain_plugin.TOP_LEVEL}/__init__.py"])

    with caplog.at_level(logging.INFO, logger=installer_base_module.__name__):
        await Installer()._run_plugin_migrations(_registry_spec())

    assert "no migrations to apply" in caplog.text
    assert _chain_plugin.DIST not in caplog.text


async def test_a_malformed_packaged_spec_is_refused_naming_its_distribution(site: Path) -> None:
    _chain_plugin.lay_out(site, spec_text="spec_version: 1\n", init_body=_RAISING_INIT)

    with pytest.raises(PluginMigrationError, match=f"could not be applied: .*{_chain_plugin.DIST}") as caught:
        await Installer()._run_plugin_migrations(_registry_spec())

    assert caught.value.__cause__ is None
