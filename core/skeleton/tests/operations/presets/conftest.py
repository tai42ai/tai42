"""Shared fixtures + helpers for the op-level preset oracles.

The op-level oracles pin the op-only branches the route round-trips do not reach —
the pure body-structure readers, the residual / typed-race error paths inside the
mutating ops, the reference graph, and the destructive projection. Each sub-surface
has its own module beside this file; the fixtures they all share live here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import Any

import pytest
from tai42_contract.manifest import ExtensionElement
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import caller_view as caller_view_module
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.ownership import share_preset

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.live_principals import every_owner_live
from ..._fakes.mcp_surface import presets_and_tools_removed_after
from ..._fakes.ownership_check import every_role_reads_every_feature, readable_whole
from ..._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {
            "title": "fx",
            "module": "tests.presets._fixtures",
            "include": ["weather", "echo", "plan_tool", "boom_tool", "secret_sink"],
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


@pytest.fixture
def ownership_gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ownership check decides each use: every role reads every feature, every owner is live, any run is allowed."""
    every_role_reads_every_feature(monkeypatch)
    monkeypatch.setattr(caller_view_module, "readable_feature_tags", readable_whole)
    every_owner_live(monkeypatch)

    async def _authorized(*_args: Any) -> None:
        return None

    monkeypatch.setattr("tai42_skeleton.authz.execution.authorize_bound_dispatch", _authorized)


async def _create(name: str, base_tool: str = "weather", **over: Any) -> None:
    # ``description`` is required non-empty on create, so the helper seeds a default
    # one; a test that exercises the description gate overrides it.
    await create_preset(
        name=name,
        base_tool=base_tool,
        description=over.get("description", "d"),
        fixed_kwargs=over.get("fixed_kwargs", {}),
        extensions=over.get("extensions", []),
        output_schema=over.get("output_schema"),
        conversions=over.get("conversions"),
    )


async def _preset(owner: str, name: str, *holds: str, share_with: list[str] | None = None) -> None:
    """``owner``'s preset ``name``, composing each of ``holds``, shared with ``share_with``."""
    with bound_caller_identity(owner):
        if holds:
            await _create(name, "plan_tool", fixed_kwargs={"plan": {"refs": list(holds)}})
        else:
            await _create(name, "echo", fixed_kwargs={"text": name}, extensions=[["exta"]])
        if share_with is not None:
            await share_preset(name, share_with)


async def stored_by_a_sibling(name: str, extensions: list[list[ExtensionElement]] | None = None) -> None:
    """A stored preset this worker binds nothing for: its record was written by a sibling."""
    body = PresetBody(base_tool="weather", description="d", extensions=extensions or [])
    await instance.app.versioning.store.create("preset", name, body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS)


def after_the_check(monkeypatch: pytest.MonkeyPatch, door: ModuleType, then: Callable[[], Awaitable[object]]) -> None:
    """Run ``then`` once ``door``'s next check of its names has passed."""
    check = door.refuse_taken_name

    async def checked_then(*args: Any, **kwargs: Any) -> None:
        await check(*args, **kwargs)
        monkeypatch.setattr(door, "refuse_taken_name", check)
        await then()

    monkeypatch.setattr(door, "refuse_taken_name", checked_then)


def take_after_the_check(
    monkeypatch: pytest.MonkeyPatch,
    door: ModuleType,
    name: str,
    *,
    display_name: str | None = None,
    bound: bool = True,
) -> None:
    """Let another create take ``name`` once ``door``'s next check of its names has passed.

    With ``display_name``, the taker's display row is written too. With ``bound`` false the taker is
    another worker's create: stored, and bound nowhere on this worker.
    """

    async def take() -> None:
        await _create(name)
        if display_name is not None:
            await instance.app.tool_meta.store.merge_meta(name, patch={"display_name": display_name})
        if not bound:
            await instance.app.preset_manager.remove(name)

    after_the_check(monkeypatch, door, take)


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

    monkeypatch.setattr(schedules_ops, "dispatch_schedule_creation", _dispatch)
    monkeypatch.setattr(schedules_ops, "authorize_submitted_tool", _allow)
    return calls
