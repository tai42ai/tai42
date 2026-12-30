"""Preset-engine test wiring: every test leaves no preset and no tool on the process app."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.presets import PresetSpec
from tai42_kit.presets.testing import StoredPresets

import tai42_skeleton.runs.chokepoint as chokepoint
from tai42_skeleton.app import instance

from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.preset_ownership import DEPLOYMENT_PRESET
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store


@pytest.fixture(autouse=True)
def _presets_and_tools_removed_after_every_test(request: pytest.FixtureRequest) -> None:
    """Every test of the package leaves no preset and no tool on the process app."""
    request.getfixturevalue(presets_and_tools_removed_after.__name__)


@pytest.fixture
def spy_store(monkeypatch) -> RecordingRunIndexStore:
    """A recording run-index store behind the run chokepoint, every run under the trace ``trace-x``."""
    store = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: "trace-x")
    return store


@pytest.fixture
def stored_presets() -> Iterator[StoredPresets]:
    """An app whose stored presets are ``p``, ``r`` and ``v``, the deployment's."""
    stored = StoredPresets()
    for name in ("p", "r", "v"):
        stored.put(name, owner="deployment")
    app: Any = SimpleNamespace(presets=stored)
    with tai42_app.bound(app):
        yield stored


async def register_deployment_preset(name: str, base_tool: str, fixed_kwargs: dict) -> None:
    """Store a deployment-owned preset over ``base_tool`` and register its active body on the process app."""
    app = instance.build_app()
    await app.presets.store.create_preset(
        PresetSpec(name=name, description="d", base_tool=base_tool, fixed_kwargs=fixed_kwargs),
        extensions=[],
        ownership=DEPLOYMENT_PRESET,
    )
    body = await app.presets.store.get_active_body(name)
    await app.preset_manager.register(name, body.base_tool, body.fixed_kwargs, body.extensions, body.description)
