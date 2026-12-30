"""The harness's fake-kinds plugin's agent kinds load whole: the module of each one its packaged spec provides
imports under a bound app.

A tool that loads an installed plugin's agent kinds imports each one's ``module``, and a refused agent-kind
declaration fails that import; every one is then registered. An item that declares routes is not imported here:
its module loads under its mount alone.
"""

from __future__ import annotations

import importlib
from importlib.resources import files

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.plugins import PluginItemKind
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME, parse_plugin_spec
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.sessions.kind_registry import installed_kind

from tai42_e2e_kinds.names import TRANSIENT_KIND_LOADED

pytestmark = pytest.mark.needs("no-stack")


def test_every_agent_kind_of_the_kinds_plugin_imports_and_registers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The transient kind registers only where the deployment turns it on; a whole load turns it on.
    monkeypatch.setenv(TRANSIENT_KIND_LOADED, "true")
    spec = parse_plugin_spec(files("tai42_e2e_kinds").joinpath(PLUGIN_SPEC_FILENAME).read_text(encoding="utf-8"))
    kinds = [item for item in spec.provides if item.kind is PluginItemKind.AGENT_KIND]
    modules = list(dict.fromkeys(item.module for item in kinds if item.module is not None))
    failed: dict[str, str] = {}
    with tai42_app.bound(TaiMCP(name="e2e-kinds-plugin")):
        for module in modules:
            try:
                importlib.import_module(module)
            except Exception as exc:
                failed[module] = f"{type(exc).__name__}: {exc}"
    assert failed == {}
    assert [item.name for item in kinds if installed_kind(item.name) is None] == []
