"""The sections a manifest write takes from the template defaults are validated, built and stored with it.

Each door writes a document that leaves a section out, over the file store and over a store that keeps its
manifest and its defaults apart from this host, on the running app: the build is the real one.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.instance import app
from tai42_skeleton.config.errors import ManifestSchemaError, UnstartableConfigError
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.service.results import ApplyResult
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.manifest import Manifest

from .._worker_bus import disable_bus
from .fake_pipeline import FakeConfigStore, _service

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

_STORED = {"default_routers": "none"}
_ABSENT_PLUGIN = {"tools": [{"title": "absent", "module": "tai42_absent_plugin"}]}
_GOOD_PLUGIN = {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"]}]}

type _Store = FileConfigManager | FakeConfigStore


def _add_mcp(document: dict[str, Any]) -> None:
    document["mcp"] = []


async def _change(service: ConfigService) -> ApplyResult:
    return await service.apply_change(_add_mcp)


async def _replace(service: ConfigService) -> ApplyResult:
    return await service.apply_replace({**_STORED, "mcp": []})


async def _env_and_change(service: ConfigService) -> ApplyResult:
    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return {"DEFAULTS_SECTION_KEY": "set"}, _add_mcp

    return await service.apply_env_and_change(prepare)


every_door = pytest.mark.parametrize("write", [_change, _replace, _env_and_change])


@pytest.fixture(params=["file", "remote"])
def store_over(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[dict[str, Any]], _Store]:
    """Builds the store holding ``_STORED`` over the given template defaults."""
    disable_bus(monkeypatch)
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)

    def build(defaults: dict[str, Any]) -> _Store:
        if request.param == "remote":
            return FakeConfigStore(manifest=dict(_STORED), defaults=copy.deepcopy(defaults))
        (tmp_path / "templates").mkdir()
        (tmp_path / "templates" / "manifest.yml").write_text(yaml.safe_dump(defaults), encoding="utf-8")
        (tmp_path / "manifest.yml").write_text(yaml.safe_dump(_STORED), encoding="utf-8")
        return FileConfigManager(config_dir_path=str(tmp_path))

    return build


def _stored_env(store: _Store) -> dict[str, str]:
    try:
        return store.read_env()
    except FileNotFoundError:
        return {}


@every_door
@pytest.mark.usefixtures("process_env_restored")
async def test_a_default_section_the_server_cannot_start_with_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch,
    store_over: Callable[[dict[str, Any]], _Store],
    write: Callable[[ConfigService], Awaitable[ApplyResult]],
) -> None:
    store = store_over(_ABSENT_PLUGIN)
    async with app.app_context(Manifest.model_validate(_STORED)):
        monkeypatch.setattr(app, "_config_manager", store)
        live = current_epoch()
        with pytest.raises(UnstartableConfigError, match="tools plugin 'tai42_absent_plugin' failed to import"):
            await write(ConfigService.from_app())
        assert current_epoch() is live

    assert store.read_manifest_preserved() == _STORED
    assert _stored_env(store) == {}


@every_door
@pytest.mark.usefixtures("process_env_restored")
async def test_a_default_section_is_served_by_this_process_and_stored_at_once(
    monkeypatch: pytest.MonkeyPatch,
    store_over: Callable[[dict[str, Any]], _Store],
    write: Callable[[ConfigService], Awaitable[ApplyResult]],
) -> None:
    store = store_over(_GOOD_PLUGIN)
    async with app.app_context(Manifest.model_validate(_STORED)):
        monkeypatch.setattr(app, "_config_manager", store)
        result = await write(ConfigService.from_app())
        assert [entry["title"] for entry in app.admin.live_manifest["tools"]] == ["fx"]
        assert "echo" in await app.tools.get_tools()

    assert store.read_manifest_preserved() == {**_STORED, **_GOOD_PLUGIN, "mcp": []}
    assert result.document == store.read_manifest_preserved()


@every_door
async def test_a_default_section_the_schema_refuses_refuses_the_write_before_the_build(
    store_over: Callable[[dict[str, Any]], _Store], write: Callable[[ConfigService], Awaitable[ApplyResult]]
) -> None:
    store = store_over({"tools": [{"title": "fx", "modul": "misspelt"}]})
    service, admin, _bus = _service(store)

    with pytest.raises(ManifestSchemaError, match=r"modul"):
        await write(service)

    assert admin.calls == 0
    assert store.read_manifest_preserved() == _STORED
    assert _stored_env(store) == {}


@every_door
async def test_a_default_section_keeps_its_env_marker_in_the_store_and_leaves_the_template_as_it_is(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[ConfigService], Awaitable[ApplyResult]]
) -> None:
    monkeypatch.setenv("DEFAULTS_SECTION_URL", "http://resolved")
    defaults = {"mcp": [], "tools": [{"title": "!ENV ${DEFAULTS_SECTION_URL}", "module": "m"}]}
    store = FakeConfigStore(manifest=dict(_STORED), defaults=copy.deepcopy(defaults))
    service, admin, _bus = _service(store)

    await write(service)

    assert store.manifest["tools"] == defaults["tools"]
    assert admin.last_manifest.tools[0].title == "http://resolved"
    assert store.manifest["tools"] is not store.defaults["tools"]
    assert store.defaults == defaults


async def test_a_section_the_write_sets_stands_over_the_default() -> None:
    store = FakeConfigStore(manifest=dict(_STORED), defaults={"mcp": [{"title": "d", "config": {"url": "http://d"}}]})
    service, _admin, _bus = _service(store)

    await service.apply_change(_add_mcp)

    assert store.manifest == {**_STORED, "mcp": []}
