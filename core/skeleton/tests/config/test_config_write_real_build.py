"""A config write proven by the running app's own epoch build: what a refused one leaves of the server.

The build runs whole here — the plugin import, the settings audit, the swap — so what a refused or
unstored write leaves behind in the process is the discard's own work.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Awaitable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from tai42_kit.logging import redaction_registrations, restore_redaction_registrations
from tai42_kit.settings import owned_env_prefixes, reset_all_settings
from tai42_kit.settings import registry as settings_registry
from tai42_kit.transport import stdio_launch as stdio_launch_module
from tests._fakes.plugin_environment_dists import install_fake_dist

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.instance import app
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.environments import activate as activate_module
from tai42_skeleton.marketplace.environments.layout import layer_dir
from tai42_skeleton.marketplace.environments.swap import point_current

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


_CALLED = "zzcallplug"
_CALLED_MANIFEST: dict[str, Any] = {**_BASE, "tools": [{"title": "called", "module": f"{_CALLED}.provider"}]}


@pytest.fixture
def call_time_plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """A plugin whose tool imports its own module at each call, by its path and from its package."""
    package = tmp_path / _CALLED
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "provider.py").write_text(
        "from tai42_contract.app import tai42_app\n"
        "OWN = object()\n"
        "@tai42_app.tools.tool\n"
        "async def zz_finds_its_own() -> list[bool]:\n"
        '    """Whether each import finds the module this tool was defined in."""\n'
        f"    from {_CALLED} import provider\n"
        f"    from {_CALLED}.provider import OWN as by_path\n"
        "    return [by_path is OWN, provider.OWN is OWN]\n"
    )
    (tmp_path / "zzbroken.py").write_text("raise RuntimeError('refused')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with settings_registry.registrations_kept():
        yield
    for name in [name for name in sys.modules if name.partition(".")[0] == _CALLED]:
        del sys.modules[name]


@pytest.mark.usefixtures("door_context", "as_the_platform", "call_time_plugin")
@pytest.mark.parametrize(
    "refused_change",
    [
        pytest.param({"lifecycle_modules": ["zzbroken"]}, id="before-the-plugin-imports-again"),
        pytest.param({"agents": [{"title": "broken", "module": "zzbroken"}]}, id="after-the-plugin-imported-again"),
    ],
)
async def test_a_refused_write_leaves_the_live_plugin_the_modules_it_imports_at_call_time(
    monkeypatch: pytest.MonkeyPatch, refused_change: dict[str, Any]
) -> None:
    disable_bus(monkeypatch)
    store = FakeConfigStore(manifest=dict(_CALLED_MANIFEST), env={})
    async with app.app_context(Manifest.model_validate(_CALLED_MANIFEST)):
        monkeypatch.setattr(app, "_config_manager", store)
        assert await app.tools.run_tool("zz_finds_its_own", {}) == [True, True]

        with pytest.raises(UnstartableConfigError, match="zzbroken"):
            await ConfigService.from_app().apply_change(lambda document: document.update(refused_change))

        assert await app.tools.run_tool("zz_finds_its_own", {}) == [True, True]

        await ConfigService.from_app().apply_change(lambda document: document.update(mcp=[]))
        assert await app.tools.run_tool("zz_finds_its_own", {}) == [True, True]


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


_LAYER_PLUGIN = "zzlayerplug"
_LAYER_MANIFEST: dict[str, Any] = {**_BASE, "tools": [{"title": "layer", "module": f"{_LAYER_PLUGIN}.provider"}]}


def _layer_build(plugins_dir: Path, build_id: str, version: str, *, importable: bool) -> None:
    """A layer build holding ``version`` of a plugin whose tool answers the version of the modules it imports."""
    package = install_fake_dist(layer_dir(plugins_dir).build(build_id), _LAYER_PLUGIN, version) / _LAYER_PLUGIN
    (package / "helper.py").write_text(f"VERSION = {version!r}\n")
    (package / "late.py").write_text(f"VERSION = {version!r}\n")
    (package / "provider.py").write_text(
        "from tai42_contract.app import tai42_app\n"
        f"import {_LAYER_PLUGIN}.helper\n"
        + ("" if importable else "raise RuntimeError('refused')\n")
        + "@tai42_app.tools.tool\n"
        "async def zz_layer_versions() -> str:\n"
        '    """The versions the tool runs."""\n'
        f"    from {_LAYER_PLUGIN}.helper import VERSION as helper\n"
        f"    from {_LAYER_PLUGIN}.late import VERSION as late\n"
        "    return f'{helper} {late}'\n"
    )


@pytest.fixture
def plugins_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """A configured plugins directory whose layer build ``b1`` is current."""
    directory = tmp_path / "plugins"
    monkeypatch.setattr(activate_module, "configured_plugins_dir", lambda: directory)
    monkeypatch.setattr(activate_module._ACTIVE, "target", None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(stdio_launch_module, "_LAUNCH", stdio_launch_module._no_exposed_commands)
    _layer_build(directory, "b1", "1.0.0", importable=True)
    point_current(layer_dir(directory), "b1")
    with settings_registry.registrations_kept():
        yield directory
    for name in [name for name in sys.modules if name.partition(".")[0] == _LAYER_PLUGIN]:
        del sys.modules[name]


async def _layer_versions() -> object:
    return await app.tools.run_tool("zz_layer_versions", {})


@pytest.mark.usefixtures("door_context", "as_the_platform")
async def test_a_write_refused_under_a_changed_layer_build_leaves_the_live_plugin_its_own_modules(
    monkeypatch: pytest.MonkeyPatch, plugins_dir: Path
) -> None:
    disable_bus(monkeypatch)
    _layer_build(plugins_dir, "b2", "2.0.0", importable=False)
    store = FakeConfigStore(manifest=dict(_LAYER_MANIFEST), env={})
    async with app.app_context(Manifest.model_validate(_LAYER_MANIFEST)):
        monkeypatch.setattr(app, "_config_manager", store)
        assert await _layer_versions() == "1.0.0 1.0.0"
        activated = activate_module._ACTIVE.target
        point_current(layer_dir(plugins_dir), "b2")

        with pytest.raises(UnstartableConfigError):
            await ConfigService.from_app().apply_change(lambda document: document.update(mcp=[]))

        assert await _layer_versions() == "1.0.0 1.0.0"
        assert activate_module._ACTIVE.target == activated


@pytest.mark.usefixtures("door_context", "as_the_platform")
async def test_a_write_the_store_refuses_under_a_changed_layer_build_leaves_the_live_plugin_its_own_modules(
    monkeypatch: pytest.MonkeyPatch, plugins_dir: Path, tmp_path: Path
) -> None:
    disable_bus(monkeypatch)
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    _layer_build(plugins_dir, "b2", "2.0.0", importable=True)
    store = _file_store(tmp_path, 'BROKEN="abc\nOTHER=1\n')
    (tmp_path / "manifest.yml").write_text(yaml.safe_dump(_LAYER_MANIFEST))
    async with app.app_context(Manifest.model_validate(_LAYER_MANIFEST)):
        monkeypatch.setattr(app, "_config_manager", store)
        assert await _layer_versions() == "1.0.0 1.0.0"
        activated = activate_module._ACTIVE.target
        point_current(layer_dir(plugins_dir), "b2")

        await _refused_by_the_store(ConfigService.from_app().apply_env_change({"PLAIN_KEY": "x"}), ValueError, "quote")

        assert await _layer_versions() == "1.0.0 1.0.0"
        assert activate_module._ACTIVE.target == activated


_UPGRADED = "zzupgradeplug"
_UPGRADED_MANIFEST: dict[str, Any] = {**_BASE, "tools": [{"title": "upgraded", "module": f"{_UPGRADED}.provider"}]}


def _upgraded_build(
    plugins_dir: Path, build_id: str, version: str, *, field: str, value: int, marker: str, importable: bool = True
) -> None:
    """A layer build holding the plugin's version whose settings have ``field`` and whose log rule masks ``marker``."""
    package = install_fake_dist(layer_dir(plugins_dir).build(build_id), _UPGRADED, version) / _UPGRADED
    (package / "settings.py").write_text(
        "from tai42_kit.logging import register_transport_redaction\n"
        "from tai42_kit.settings import TaiBaseSettings, register_settings_reset, settings_cache\n"
        "class UpgradedSettings(TaiBaseSettings):\n"
        "    model_config = {'env_prefix': 'ZZUPGRADEPLUG_'}\n"
        f"    {field}: int = {value}\n"
        "@settings_cache\n"
        "def upgraded_settings() -> UpgradedSettings:\n"
        "    return UpgradedSettings()\n"
        "RESETS = []\n"
        "@register_settings_reset\n"
        "def count_reset() -> None:\n"
        "    RESETS.append(1)\n"
        f"register_transport_redaction('{_UPGRADED}', markers=('{marker}',), redact=lambda _text: 'masked')\n"
    )
    (package / "provider.py").write_text(
        "from tai42_contract.app import tai42_app\n"
        f"from {_UPGRADED}.settings import upgraded_settings\n"
        + ("" if importable else "raise RuntimeError('refused')\n")
        + "@tai42_app.tools.tool\n"
        "async def zz_upgraded_limit() -> int:\n"
        '    """The limit the plugin\'s settings give."""\n'
        f"    return upgraded_settings().{field}\n"
    )


@pytest.fixture
def upgraded_plugin(plugins_dir: Path) -> Iterator[Path]:
    """The plugins directory whose current build ``b1`` holds the plugin's first version."""
    _upgraded_build(plugins_dir, "b1", "1.0.0", field="limit", value=7, marker="zzone-")
    redaction = redaction_registrations()
    yield plugins_dir
    restore_redaction_registrations(redaction)
    for name in [name for name in sys.modules if name.partition(".")[0] == _UPGRADED]:
        del sys.modules[name]


def _disk_full(*_args: object, **_kwargs: object) -> None:
    raise OSError(28, "No space left on device")


@pytest.mark.usefixtures("door_context", "as_the_platform")
@pytest.mark.parametrize("refused_by", ["the-new-version", "the-store"])
async def test_a_plugin_upgrade_given_up_leaves_the_live_version_its_own_registrations(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, upgraded_plugin: Path, refused_by: str
) -> None:
    disable_bus(monkeypatch)
    by_the_store = refused_by == "the-store"
    _upgraded_build(upgraded_plugin, "b2", "2.0.0", field="ceiling", value=9, marker="zztwo-", importable=by_the_store)
    store = FakeConfigStore(manifest=dict(_UPGRADED_MANIFEST), env={})
    async with app.app_context(Manifest.model_validate(_UPGRADED_MANIFEST)):
        monkeypatch.setattr(app, "_config_manager", store)
        assert await app.tools.run_tool("zz_upgraded_limit", {}) == 7
        live, serving = sys.modules[f"{_UPGRADED}.settings"], current_epoch()
        point_current(layer_dir(upgraded_plugin), "b2")

        with monkeypatch.context() as patched:
            if by_the_store:
                patched.setattr(store, "mutate_manifest", _disk_full)
            with pytest.raises(OSError if by_the_store else UnstartableConfigError):
                await ConfigService.from_app().apply_change(lambda document: document.update(mcp=[]))

        assert current_epoch() is serving
        assert await app.tools.run_tool("zz_upgraded_limit", {}) == 7
        live.RESETS.clear()
        reset_all_settings()
        assert live.RESETS == [1]
        caplog.clear()
        logging.getLogger("httpx").warning("zzone-secret")
        assert [record.getMessage() for record in caplog.records if record.name == "httpx"] == ["masked"]

        point_current(layer_dir(upgraded_plugin), "b1")
        await ConfigService.from_app().apply_change(lambda document: document.update(mcp=[]))
        assert await app.tools.run_tool("zz_upgraded_limit", {}) == 7
