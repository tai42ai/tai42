"""The preflight every boot, reload and ``tai setup --recover`` runs refuses a ``tools`` row missing its connector.

A neutral plugin is laid out on an isolated ``sys.path`` with a packaged spec whose tool item
ships a connector or uses one; a hand-written row loading that tool's module with no
``connector`` is refused, naming the row and the connector, before any module of the plugin
imports.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_skeleton.app.lifecycle.manifest_imports import prepare_manifest_imports
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError

from ...db import _chain_plugin as probe


@pytest.fixture(params=[False, True], ids=["ships", "uses"])
def connector_probe(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The neutral plugin, its tool shipping or using :data:`probe.CONNECTOR`, on an isolated ``sys.path``."""
    with probe.installed_on_sys_path(
        tmp_path / "site", monkeypatch, spec_text=probe.connector_spec_yaml(uses=request.param)
    ):
        yield


def _manifest(row: dict[str, str]) -> Manifest:
    return Manifest.model_validate({"default_routers": "none", "tools": [row]})


async def _no_schema_gate(manifest: Manifest, installed: object) -> None:
    """Stand in for the schema gate, which is not what these cases read."""


@pytest.mark.usefixtures("connector_probe")
def test_the_preflight_refuses_a_row_of_the_plugins_tool_without_its_connector() -> None:
    with pytest.raises(CorePluginBootError) as excinfo:
        asyncio.run(prepare_manifest_imports(_manifest({"title": "Chainprobe", "module": probe.TOOLS_MODULE})))

    assert str(excinfo.value) == probe.missing_connector_refusal("Chainprobe")
    assert probe.TOOLS_MODULE not in sys.modules
    assert probe.TOP_LEVEL not in sys.modules


@pytest.mark.usefixtures("connector_probe")
def test_the_preflight_passes_the_row_the_installer_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tai42_skeleton.app.lifecycle.manifest_imports.assert_deployment_schemas_applied", _no_schema_gate
    )
    row = {"title": probe.TOOLS_MODULE, "module": probe.TOOLS_MODULE, "connector": probe.CONNECTOR}

    asyncio.run(prepare_manifest_imports(_manifest(row)))


@pytest.mark.usefixtures("connector_probe")
def test_the_preflight_passes_a_row_of_a_module_no_connector_item_declares(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tai42_skeleton.app.lifecycle.manifest_imports.assert_deployment_schemas_applied", _no_schema_gate
    )

    asyncio.run(prepare_manifest_imports(_manifest({"title": "local", "module": f"{probe.TOP_LEVEL}.local"})))
