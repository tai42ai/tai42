"""Preset-engine test wiring.

The router/extension test dirs bind the process app singleton at collection so the
``@tai42_app`` decorators (routes, tools, extensions) that fire at module import land
on a live app; the preset-engine tests import ``_fixtures`` (which decorates tools
+ extensions) the same way, so bind here too.
"""

from __future__ import annotations

import pytest
from tai42_contract.agent.base import PresetSpec
from tai42_contract.app import tai42_app

import tai42_skeleton.runs.chokepoint as chokepoint
from tai42_skeleton.app import instance

from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.preset_ownership import DEPLOYMENT_PRESET
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store

tai42_app.bind(instance.build_app())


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
