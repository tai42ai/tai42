"""Shared fixtures + helpers for the op-level preset oracles.

The op-level oracles pin the op-only branches the route round-trips do not reach —
the pure body-structure readers, the residual / typed-race error paths inside the
mutating ops, the reference graph, and the destructive projection. Each sub-surface
has its own module beside this file; the fixtures they all share live here.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.presets.errors import PresetNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations import schedules as schedules_ops

from ..._fakes.mcp_surface import presets_and_tools_removed_after

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {
            "title": "fx",
            "module": "tests.presets._fixtures",
            "include": ["weather", "echo", "plan_tool", "boom_tool", "secret_sink"],
        }
    ],
    "agents": [
        {
            "title": "ag",
            "module": "tests.routers._authoring_fixtures",
            "include": ["authorable_agent", "locked_agent"],
        }
    ],
}


@pytest.fixture(autouse=True)
def _presets_and_tools_removed_after_every_test(request: pytest.FixtureRequest) -> None:
    """Every test of the package leaves no preset and no tool on the process app."""
    request.getfixturevalue(presets_and_tools_removed_after.__name__)


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


@pytest.fixture(autouse=True)
def _presets_owned_by_the_deployment(ownership_gate_off: None) -> None:
    """The deployment's own principal owns every preset these oracles write, as with access control off."""


async def _create(name: str, base_tool: str = "weather", **over: Any) -> None:
    # ``description`` is required non-empty on create, so the helper seeds a default
    # one; a test that exercises the description gate overrides it.
    await preset_ops.create_preset(
        name=name,
        base_tool=base_tool,
        description=over.get("description", "d"),
        fixed_kwargs=over.get("fixed_kwargs", {}),
        extensions=over.get("extensions", []),
        output_schema=over.get("output_schema"),
    )


async def preset_stored(name: str) -> bool:
    """Whether the preset store holds ``name``."""
    try:
        await instance.app.presets.store.get_preset(name)
    except PresetNotFoundError:
        return False
    return True


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The schedule door's dispatch, recorded instead of run: a refused create records nothing."""
    calls: list[str] = []

    async def _dispatch(dispatch_name: str, coro_factory: Any) -> Any:
        calls.append(dispatch_name)
        return {"scheduled": dispatch_name}

    async def _allow(tool_name: str, arguments: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(schedules_ops, "_dispatch_schedule_creation", _dispatch)
    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _allow)
    return calls
