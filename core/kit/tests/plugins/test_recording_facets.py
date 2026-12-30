"""The recording app facets a plugin registers into, the loader that imports a module under a
fresh recording app, the package re-import that drops and re-imports a whole package, and the
hold that keeps a block's registrations out of an app's facets."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app

from tai42_kit.plugins.testing import (
    RecordingBackends,
    RecordingExtensions,
    RecordingLifecycle,
    RecordingStorage,
    RecordingTools,
    package_reimport,
    registrations_kept,
    registrations_loader,
)


def _hook() -> None:
    return None


def test_recording_tools_registers_bare_and_decorated_tools_with_their_tags() -> None:
    tools = RecordingTools()
    tools.tool(_hook)

    @tools.tool(tags={"admin"})
    def tagged() -> None:
        return None

    assert tools.registered == {"_hook": _hook, "tagged": tagged}
    assert tools.tags == {"_hook": set(), "tagged": {"admin"}}


def test_recording_extensions_registers_each_factory_under_its_name_with_its_kind() -> None:
    extensions = RecordingExtensions()
    extensions.extension(_hook, kind="backend")
    extensions.extension(kind="backend", name="named")(_hook)
    assert extensions.registered == {"_hook": ("backend", _hook), "named": ("backend", _hook)}


def test_recording_backends_and_storage_keep_the_registered_class() -> None:
    backends, storage = RecordingBackends(), RecordingStorage()
    backends.register_backend()(SimpleNamespace)
    storage.register_storage(SimpleNamespace)
    assert backends.registered_cls is SimpleNamespace
    assert isinstance(backends.instance, SimpleNamespace)
    assert storage.registered is SimpleNamespace


def test_recording_lifecycle_keeps_each_hook_kind_in_order() -> None:
    lifecycle = RecordingLifecycle()
    for register in (
        lifecycle.on_startup,
        lifecycle.on_shutdown,
        lifecycle.on_reload,
        lifecycle.on_post_swap,
        lifecycle.on_fleet_op_applied,
    ):
        assert register(_hook) is _hook
    assert lifecycle.startup_hooks == lifecycle.shutdown_hooks == lifecycle.reload_hooks == [_hook]
    assert lifecycle.post_swap_hooks == lifecycle.fleet_op_applied_hooks == [_hook]


def test_recording_lifecycle_keeps_each_periodic_loops_cancel() -> None:
    lifecycle = RecordingLifecycle()

    async def cancel() -> None: ...

    lifecycle.register_periodic_loop(cancel)
    assert lifecycle.periodic_loops == [cancel]
    assert lifecycle.registrations()["periodic_loops"] == [cancel]


def test_recording_lifecycle_counts_the_drain_exemptions_asked_of_it() -> None:
    lifecycle = RecordingLifecycle()
    assert lifecycle.drain_exemptions == 0
    lifecycle.exempt_current_request_from_drain()
    lifecycle.exempt_current_request_from_drain()
    assert lifecycle.drain_exemptions == 2


@pytest.fixture
def plugin_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    package = tmp_path / "stand_in_plugin"
    package.mkdir()
    (package / "__init__.py").write_text("from . import tools\n")
    (package / "tools.py").write_text(
        "from tai42_contract.app import tai42_app\n\n\n@tai42_app.tools.tool\ndef ping() -> str:\n    return 'pong'\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    yield "stand_in_plugin"
    for name in [name for name in sys.modules if name.split(".")[0] == "stand_in_plugin"]:
        del sys.modules[name]


def test_registrations_loader_imports_each_load_under_a_fresh_app(plugin_package: str) -> None:
    before = SimpleNamespace(tools=RecordingTools())
    with tai42_app.bound(before):
        with registrations_loader(lambda: SimpleNamespace(tools=RecordingTools())) as load:
            first = load(f"{plugin_package}.tools")
            second = load(f"{plugin_package}.tools")
            assert first is not second
            assert list(first.tools.registered) == list(second.tools.registered) == ["ping"]
        assert before.tools.registered == {}
        assert tai42_app.tools is before.tools


def test_package_reimport_hands_back_a_fresh_package_and_restores_the_one_before(plugin_package: str) -> None:
    app = SimpleNamespace(tools=RecordingTools())
    with tai42_app.bound(app):
        package = __import__(plugin_package)
        with package_reimport(package) as reimport:
            fresh = reimport()
            assert fresh is not package
            assert sys.modules[f"{plugin_package}.tools"] is fresh.tools
        assert sys.modules[plugin_package] is package
        assert sys.modules[f"{plugin_package}.tools"] is package.tools


def _other() -> None:
    return None


def test_registrations_kept_gives_each_facet_back_what_it_held_on_entry() -> None:
    app = SimpleNamespace(
        tools=RecordingTools(),
        extensions=RecordingExtensions(),
        backends=RecordingBackends(),
        storage=RecordingStorage(),
        lifecycle=RecordingLifecycle(),
        config=object(),
    )
    app.tools.tool(_hook, tags={"admin"})
    app.extensions.extension(_hook, kind="backend")
    app.backends.register_backend()(SimpleNamespace)
    app.lifecycle.on_startup(_hook)
    tools, tags, extensions = app.tools.registered, app.tools.tags, app.extensions.registered
    hooks, instance = app.lifecycle.startup_hooks, app.backends.instance

    with registrations_kept(app):
        app.tools.tool(_other)
        app.extensions.extension(_other, kind="backend")
        app.backends.register_backend()(dict)
        app.storage.register_storage(SimpleNamespace)
        app.lifecycle.on_startup(_other)
        app.lifecycle.on_fleet_op_applied(_other)
        assert list(app.tools.registered) == ["_hook", "_other"]
        assert app.lifecycle.startup_hooks == [_hook, _other]

    assert app.tools.registered is tools
    assert tools == {"_hook": _hook}
    assert app.tools.tags is tags
    assert tags == {"_hook": {"admin"}}
    assert app.extensions.registered is extensions
    assert extensions == {"_hook": ("backend", _hook)}
    assert app.backends.registered_cls is SimpleNamespace
    assert app.backends.instance is instance
    assert app.storage.registered is None
    assert app.lifecycle.startup_hooks is hooks
    assert hooks == [_hook]
    assert app.lifecycle.fleet_op_applied_hooks == []
