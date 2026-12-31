"""A config write proven by the running app's own epoch build: what a refused one leaves of the server.

The build runs whole here — the plugin import, the settings audit, the swap — so what a refused or
unstored write leaves behind in the process is the discard's own work.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Awaitable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from tai42_kit.settings import owned_env_prefixes
from tai42_kit.settings import registry as settings_registry

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.instance import app
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.manifest import Manifest

from .._worker_bus import disable_bus
from .fake_pipeline import FakeConfigStore

pytestmark = pytest.mark.usefixtures("process_env_restored")

_BASE: dict[str, Any] = {"default_routers": "none"}
_PLUGIN_ROW = {"title": "probe", "module": "zzprobeplug.provider"}
_OWNED_PREFIX = "ZZPROBEPLUG_"
_UNKNOWN_KEY = f"{_OWNED_PREFIX}OLD"


@pytest.fixture
def probe_plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """A plugin package on the path whose settings sibling owns ``ZZPROBEPLUG_``, its leaf the module a row names."""
    package = tmp_path / "zzprobeplug"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "settings.py").write_text(
        "from typing import ClassVar\n"
        "from pydantic_settings import SettingsConfigDict\n"
        "from tai42_kit.settings import TaiBaseSettings\n"
        "class ProbeSettings(TaiBaseSettings):\n"
        f"    model_config = SettingsConfigDict(env_prefix='{_OWNED_PREFIX}')\n"
        "    env_prefix_owned: ClassVar[bool] = True\n"
        "    limit: int = 1\n"
    )
    (package / "provider.py").write_text(
        "from tai42_contract.app import tai42_app\n"
        "from zzprobeplug.settings import ProbeSettings\n"
        "@tai42_app.tools.tool\n"
        "async def zz_probe_limit() -> int:\n"
        '    """The probe\'s limit."""\n'
        "    return ProbeSettings().limit\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with settings_registry.registrations_kept():
        yield
    for name in [name for name in sys.modules if name.partition(".")[0] == "zzprobeplug"]:
        del sys.modules[name]


def _add_plugin(document: dict[str, Any]) -> None:
    document["tools"] = [dict(_PLUGIN_ROW)]


async def _drop_unknown_key(_stored: Mapping[str, str]) -> tuple[dict[str, str], Any]:
    return {_UNKNOWN_KEY: ""}, _add_plugin


async def test_a_refused_plugin_leaves_the_next_writes_free_and_loads_once_its_config_is_mended(
    monkeypatch: pytest.MonkeyPatch, probe_plugin: None
) -> None:
    disable_bus(monkeypatch)
    store = FakeConfigStore(manifest=dict(_BASE), env={_UNKNOWN_KEY: "1"})
    async with app.app_context(Manifest.model_validate(_BASE)):
        monkeypatch.setattr(app, "_config_manager", store)

        with pytest.raises(UnstartableConfigError, match=_UNKNOWN_KEY):
            await ConfigService.from_app().apply_change(_add_plugin)
        assert _OWNED_PREFIX not in owned_env_prefixes()

        await ConfigService.from_app().apply_env_change({"PLAIN_KEY": "2"})
        await ConfigService.from_app().apply_change(lambda document: document.update(mcp=[]))
        assert store.env["PLAIN_KEY"] == "2"
        assert store.manifest["mcp"] == []

        await ConfigService.from_app().apply_env_and_change(_drop_unknown_key)
        assert store.manifest["tools"] == [_PLUGIN_ROW]
        # Its settings module stayed imported from the refused build; its group is registered again.
        assert _OWNED_PREFIX in owned_env_prefixes()


def _file_store(directory: Path, env: str) -> FileConfigManager:
    (directory / "manifest.yml").write_text(yaml.safe_dump(_BASE))
    (directory / ".env").write_text(env)
    return FileConfigManager(config_dir_path=str(directory))


async def _refused_by_the_store(write: Awaitable[object], error: type[Exception], text: str) -> None:
    """Await ``write``: it raises the store's ``error``, and the generation that served before still serves."""
    serving = current_epoch()
    with pytest.raises(error, match=text) as raised:
        await write
    assert type(raised.value) is error
    assert current_epoch() is serving


async def test_an_env_the_store_cannot_write_changes_nothing_on_this_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    disable_bus(monkeypatch)
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    monkeypatch.delenv("PLAIN_KEY", raising=False)
    store = _file_store(tmp_path, 'BROKEN="abc\nOTHER=1\n')
    async with app.app_context(Manifest.model_validate(_BASE)):
        monkeypatch.setattr(app, "_config_manager", store)
        stored = (tmp_path / ".env").read_text()

        await _refused_by_the_store(ConfigService.from_app().apply_env_change({"PLAIN_KEY": "x"}), ValueError, "quote")

        assert "PLAIN_KEY" not in os.environ
        assert (tmp_path / ".env").read_text() == stored


async def test_a_manifest_the_store_cannot_write_changes_nothing_on_this_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    disable_bus(monkeypatch)
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    store = _file_store(tmp_path, "")

    def _busy(path: str, _content: str) -> None:
        raise OSError(16, "Device or resource busy", path)

    async with app.app_context(Manifest.model_validate(_BASE)):
        monkeypatch.setattr(app, "_config_manager", store)
        monkeypatch.setattr(store, "_atomic_write", _busy)

        await _refused_by_the_store(
            ConfigService.from_app().apply_change(
                lambda document: document.update(tools=[{"title": "fx", "module": "tests.presets._fixtures"}])
            ),
            OSError,
            "Device or resource busy",
        )

        assert app.admin.live_manifest["tools"] == []
        assert "tools" not in store.read_manifest_preserved()


async def _refusal_of(change: Awaitable[object]) -> str:
    with pytest.raises(UnstartableConfigError) as refused:
        await change
    return str(refused.value)


async def test_a_tool_the_server_does_not_have_is_named_in_the_refusal(
    monkeypatch: pytest.MonkeyPatch, probe_plugin: None
) -> None:
    disable_bus(monkeypatch)
    store = FakeConfigStore(manifest=dict(_BASE), env={})
    async with app.app_context(Manifest.model_validate(_BASE)):
        monkeypatch.setattr(app, "_config_manager", store)

        refused = await _refusal_of(
            ConfigService.from_app().apply_change(
                lambda document: document.update(tools=[{**_PLUGIN_ROW, "include": ["zz_absent"]}])
            )
        )

    assert refused == "the server cannot start with this config: Tools 'zz_absent' not found in server."
    assert store.persisted == []


async def test_a_value_a_plugins_settings_refuse_at_its_import_is_named_by_its_field_alone(
    monkeypatch: pytest.MonkeyPatch, probe_plugin: None, tmp_path: Path
) -> None:
    disable_bus(monkeypatch)
    (tmp_path / "zzprobeplug" / "provider.py").write_text(
        "from zzprobeplug.settings import ProbeSettings\nSETTINGS = ProbeSettings()\n"
    )
    store = FakeConfigStore(manifest=dict(_BASE), env={f"{_OWNED_PREFIX}LIMIT": "s3cr3t"})
    async with app.app_context(Manifest.model_validate(_BASE)):
        monkeypatch.setattr(app, "_config_manager", store)

        refused = await _refusal_of(ConfigService.from_app().apply_change(_add_plugin))

    assert "tools plugin 'zzprobeplug.provider' failed to import: ProbeSettings refuses limit: int_parsing;" in refused
    assert "s3cr3t" not in refused
