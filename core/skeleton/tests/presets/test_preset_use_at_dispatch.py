"""A preset's use at the dispatch gate, on the in-process ``run_tool`` seam and the client-tool handle.

A dispatch of a preset, or of one of its extension branches, is a use of the preset asked of the
one ownership check before anything runs: a disabled preset, or one out of the caller's reach, is
refused with no dispatch scope opened and no body run. A tool that is no preset reads no ownership
record. The ownership refusal comes before the tier fence's.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.agent.base import PresetSpec
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetOwnership
from tests.tools._client_handle_counter import BODY_RUNS

import tai42_skeleton.operations._authority as authority
import tai42_skeleton.tools.binding.dispatch as dispatch_module
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.presets import ownership as preset_ownership
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.tools.dispatch_scope import dispatch_scope

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from ..versioning.conftest import FakeVersioningPg

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"]},
        {"title": "handle", "module": "tests.tools._client_handle_fixtures", "include": ["five_fields"]},
    ],
}

_DISABLED = PresetOwnership(owner="deployment", enabled=False)


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


def _in_app(body: Callable[[], Coroutine[Any, Any, None]]) -> None:
    async def run() -> None:
        async with app.app_context(_manifest()):
            await body()

    asyncio.run(run())


async def _store(name: str, base_tool: str, ownership: PresetOwnership, **spec: Any) -> None:
    extensions = spec.pop("extensions", [])
    await app.presets.store.create_preset(
        PresetSpec(name=name, description="d", base_tool=base_tool, fixed_kwargs=spec),
        extensions=extensions,
        ownership=ownership,
    )
    body = await app.presets.store.get_active_body(name)
    await app.preset_manager.register(name, body.base_tool, body.fixed_kwargs, body.extensions, body.description)


@pytest.fixture
def opened_scopes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The key of every dispatch scope the ``run_tool`` seam opens."""
    opened: list[str] = []

    @asynccontextmanager
    async def _recording(scope_app: Any, key: str, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        opened.append(key)
        async with dispatch_scope(scope_app, key, *args, **kwargs) as scope:
            yield scope

    monkeypatch.setattr(dispatch_module, "dispatch_scope", _recording)
    return opened


@pytest.fixture
def ownership_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of every preset ownership record a dispatch reads from the store."""
    reads: list[str] = []
    stored = preset_ownership.stored_ownership

    async def _counting(name: str) -> PresetOwnership:
        reads.append(name)
        return await stored(name)

    monkeypatch.setattr(preset_ownership, "stored_ownership", _counting)
    return reads


@pytest.fixture
def _ownership_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=False)


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = AccessControlSettings(enable=True)
    monkeypatch.setattr(check_module, "access_control_settings", lambda: gate)


@pytest.fixture(autouse=True)
def _body_runs() -> None:
    BODY_RUNS.clear()


@pytest.mark.usefixtures("_ownership_gate_off")
def test_a_disabled_preset_is_refused_at_run_tool_before_any_scope(
    pg: FakeVersioningPg, opened_scopes: list[str]
) -> None:
    async def body() -> None:
        await _store("p", "five_fields", _DISABLED, a=1, b="x")
        with pytest.raises(RecordDisabledError, match=r"^preset p is disabled$"):
            await app.tools.run_tool("p", {})

    _in_app(body)
    assert opened_scopes == []
    assert BODY_RUNS == {}


@pytest.mark.usefixtures("gate_on")
def test_a_preset_out_of_the_caller_s_reach_is_refused_at_run_tool(
    pg: FakeVersioningPg, opened_scopes: list[str]
) -> None:
    async def body() -> None:
        await _store("p", "five_fields", PresetOwnership(owner="alice"), a=1, b="x")
        with (
            bound_caller_identity("bob"),
            pytest.raises(RecordOutOfReachError, match=r"^preset p is not yours or does not exist$"),
        ):
            await app.tools.run_tool("p", {})

    _in_app(body)
    assert opened_scopes == []
    assert BODY_RUNS == {}


@pytest.mark.usefixtures("_ownership_gate_off")
def test_a_branch_of_a_disabled_preset_is_refused_naming_the_preset(pg: FakeVersioningPg) -> None:
    async def body() -> None:
        await _store("shouty", "echo", _DISABLED, extensions=[["exta"]])
        with pytest.raises(RecordDisabledError, match=r"^preset shouty is disabled$"):
            await app.tools.run_tool("shouty_exta", {"text": "hi"})

    _in_app(body)


@pytest.mark.usefixtures("_ownership_gate_off")
def test_an_enabled_preset_and_its_branch_run_after_one_ownership_read_each(
    pg: FakeVersioningPg, ownership_reads: list[str]
) -> None:
    async def body() -> None:
        await _store("shouty", "echo", PresetOwnership(owner="deployment"), extensions=[["exta"]])
        assert await app.tools.run_tool("shouty", {"text": "hi"}) == "hi"
        assert await app.tools.run_tool("shouty_exta", {"text": "hi"}) == "hi|a"

    _in_app(body)
    assert ownership_reads == ["shouty", "shouty"]


@pytest.mark.usefixtures("_ownership_gate_off")
def test_a_tool_that_is_no_preset_reads_no_ownership_record(pg: FakeVersioningPg, ownership_reads: list[str]) -> None:
    async def body() -> None:
        assert await app.tools.run_tool("echo", {"text": "hi"}) == "hi"

    _in_app(body)
    assert ownership_reads == []


@pytest.mark.usefixtures("_ownership_gate_off")
def test_the_ownership_refusal_comes_before_the_tier_fence(
    pg: FakeVersioningPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fence_reached() -> Any:
        raise AssertionError("the fence must not be reached for a preset the caller may not use")

    monkeypatch.setattr(authority, "resolve_caller", _fence_reached)

    async def body() -> None:
        app.tools.register_tier("five_fields", "fenced")
        await _store("p", "five_fields", _DISABLED, a=1, b="x")
        with pytest.raises(RecordDisabledError, match=r"^preset p is disabled$"):
            await app.tools.run_tool("p", {})

    _in_app(body)


@pytest.mark.usefixtures("_ownership_gate_off")
def test_a_disabled_preset_is_refused_at_the_client_tool_handle_before_its_body(pg: FakeVersioningPg) -> None:
    async def body() -> None:
        await _store("p", "five_fields", _DISABLED, a=1, b="x")
        (handle,) = await app.tools.get_client_tools(["p"])
        with pytest.raises(RecordDisabledError, match=r"^preset p is disabled$"):
            await handle.invoke({})

    _in_app(body)
    assert BODY_RUNS == {}
