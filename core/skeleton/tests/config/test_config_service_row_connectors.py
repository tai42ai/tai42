"""Every manifest and env write refuses a ``tools`` row of a connector item that names no connector.

A neutral plugin is laid out on an isolated ``sys.path`` with a packaged spec whose tool item
ships a connector or uses one; the write is validated against the packages installed when it
is made, refused with the row and the connector named, and nothing is persisted.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ..db import _chain_plugin as probe
from .fake_pipeline import (
    FakeConfigStore,
    _reset_settings_after,  # noqa: F401  — autouse fixture, active on import
    _service,
    _with_bus,
)

# The door's edge settles the writer's exit its change owes; these tests drive the door below it.
pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_ROW = {"title": "Chainprobe", "module": probe.TOOLS_MODULE}


@pytest.fixture(params=[False, True], ids=["ships", "uses"])
def connector_probe(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The neutral plugin, its tool shipping or using :data:`probe.CONNECTOR`, on an isolated ``sys.path``."""
    with probe.installed_on_sys_path(
        tmp_path / "site", monkeypatch, spec_text=probe.connector_spec_yaml(uses=request.param)
    ):
        yield


@pytest.mark.usefixtures("connector_probe")
async def test_a_manifest_write_refuses_the_row_and_persists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, admin, bus = _service(store)

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        await service.apply_replace({"tools": [dict(_ROW)]})

    assert str(excinfo.value) == probe.missing_connector_refusal("Chainprobe")
    assert store.manifest == {"mcp": []}
    assert store.persisted == []
    assert admin.calls == 0
    assert bus.publish_calls == []


@pytest.mark.usefixtures("connector_probe")
async def test_an_env_write_over_a_stored_manifest_holding_the_row_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_bus(monkeypatch)
    store = FakeConfigStore(manifest={"tools": [dict(_ROW)]}, env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match=r"^manifest: tools row ") as excinfo:
        await service.apply_env_change({"NEW_KEY": "v"})

    assert str(excinfo.value) == probe.missing_connector_refusal("Chainprobe")
    assert store.env == {}
    assert store.env_writes == []
    assert admin.calls == 0


@pytest.mark.usefixtures("connector_probe")
async def test_a_manifest_write_of_the_row_the_installer_writes_is_persisted(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_bus(monkeypatch)
    store = FakeConfigStore(manifest={"mcp": []})
    service, _admin, _bus = _service(store)
    document: dict[str, Any] = {
        "tools": [{"title": probe.TOOLS_MODULE, "module": probe.TOOLS_MODULE, "connector": probe.CONNECTOR}]
    }

    await service.apply_replace(document)

    assert store.manifest == document
