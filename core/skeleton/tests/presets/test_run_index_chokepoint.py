"""The runs-index write GATE at the real ``run_tool`` chokepoint.

Drives the true bind path (``app.app_context`` + the live tool registry over the fake
Postgres) so the outermost-only decision is exercised end-to-end: one row per OUTERMOST
dispatch of any tool — its kind, door, principal and key, and the preset where it is one's —
a NESTED dispatch writes NO second row, and the row's id is deposited on the door's context
for the dispatch, nested dispatches reading the same id. The runs-index store is a spy (the ``run_index``
table itself is covered by ``tests/runs/test_store.py``); the trace-id sample is stubbed
so the gate test carries no monitoring dependency.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.agent.base import PresetSpec

import tai42_skeleton.runs.chokepoint as chokepoint
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring import init_monitoring, reset_monitoring

from .._fakes.preset_ownership import DEPLOYMENT_PRESET
from .._fakes.recording_monitoring import RecordingMonitoring
from ..versioning.conftest import FakeVersioningPg

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")

_MANIFEST = {
    "tools": [
        {
            "title": "fx",
            "module": "tests.presets._run_index_fixtures",
            "include": [
                "leaf",
                "redispatch",
                "read_run",
                "nested_read_run",
                "report_usage",
                "report_usage_and_redispatch",
                "read_run_as_reaction",
                "react_inside_this_dispatch",
            ],
        }
    ],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


class _SpyStore:
    def __init__(self) -> None:
        self.starts: list[dict] = []
        self.terminals: list[dict] = []

    async def insert_start(
        self,
        run_id,
        *,
        kind,
        door,
        principal,
        key,
        tool_name,
        preset_name,
        preset_version,
        trace_id,
        interaction_id,
        started_at,
    ):
        self.starts.append(
            {
                "run_id": run_id,
                "preset_name": preset_name,
                "preset_version": preset_version,
                "interaction_id": interaction_id,
                "trace_id": trace_id,
                "kind": kind,
                "door": door,
                "principal": principal,
                "key": key,
            }
        )

    async def update_outcome(
        self,
        run_id,
        outcome,
        ended_at,
        *,
        trace_id=None,
        interaction_id=None,
        resumed_interactions=None,
        attempts=None,
        connections=None,
        usage=None,
    ):
        self.terminals.append({"run_id": run_id, "outcome": outcome, "interaction_id": interaction_id, "usage": usage})


async def _register(name: str, base_tool: str, fixed_kwargs: dict) -> None:
    await app.presets.store.create_preset(
        PresetSpec(name=name, description="d", base_tool=base_tool, fixed_kwargs=fixed_kwargs),
        extensions=[],
        ownership=DEPLOYMENT_PRESET,
    )
    body = await app.presets.store.get_active_body(name)
    await app.preset_manager.register(name, body.base_tool, body.fixed_kwargs, body.extensions, body.description)


@pytest.fixture
def spy_store(monkeypatch) -> _SpyStore:
    store = _SpyStore()
    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _c: True)
    monkeypatch.setattr(chokepoint, "get_run_index_store", lambda: store)
    monkeypatch.setattr(chokepoint, "_safe_trace_id", lambda: "trace-x")
    return store


def test_outermost_preset_dispatch_writes_one_row(pg: FakeVersioningPg, spy_store: _SpyStore):
    async def run():
        async with app.app_context(_manifest()):
            await _register("inner", "leaf", {"city": "paris"})
            assert await app.tools.run_tool("inner", {}) == {"city": "paris"}

    asyncio.run(run())
    assert [(s["preset_name"], s["preset_version"]) for s in spy_store.starts] == [("inner", 1)]
    assert [(s["kind"], s["door"]) for s in spy_store.starts] == [("tool", "api:tools")]
    assert [t["outcome"] for t in spy_store.terminals] == ["success"]


def test_nested_sub_preset_dispatch_writes_only_one_row(pg: FakeVersioningPg, spy_store: _SpyStore):
    async def run():
        async with app.app_context(_manifest()):
            await _register("inner", "leaf", {"city": "paris"})
            await _register("outer", "redispatch", {"target": "inner"})
            # ``outer`` dispatches ``redispatch``, whose body re-enters run_tool on
            # ``inner`` — a nested preset dispatch.
            assert await app.tools.run_tool("outer", {}) == {"city": "paris"}

    asyncio.run(run())
    # Exactly ONE row — the OUTERMOST (``outer``); the nested ``inner`` dispatch wrote nothing.
    assert [s["preset_name"] for s in spy_store.starts] == ["outer"]
    assert len(spy_store.terminals) == 1


def test_a_plain_tool_call_writes_one_row_with_no_preset(pg: FakeVersioningPg, spy_store: _SpyStore):
    async def run():
        async with app.app_context(_manifest()):
            assert await app.tools.run_tool("leaf", {"city": "x"}) == {"city": "x"}

    asyncio.run(run())
    assert [(s["kind"], s["door"], s["preset_name"], s["preset_version"]) for s in spy_store.starts] == [
        ("tool", "api:tools", None, None)
    ]
    assert [t["outcome"] for t in spy_store.terminals] == ["success"]


def _figures(terminal: dict) -> tuple[object, object, object]:
    usage = terminal["usage"]
    if usage is None:
        return (None, None, None)
    return (usage.input_tokens, usage.output_tokens, usage.cost_usd)


def test_the_usage_a_tool_reports_is_written_on_its_row(pg: FakeVersioningPg, spy_store: _SpyStore):
    async def run():
        async with app.app_context(_manifest()):
            await app.tools.run_tool("report_usage", {"input_tokens": 7, "output_tokens": 3})

    asyncio.run(run())
    [terminal] = spy_store.terminals
    assert _figures(terminal) == (7, 3, None)


def test_a_nested_dispatchs_usage_is_summed_on_the_outermost_row(pg: FakeVersioningPg, spy_store: _SpyStore):
    async def run():
        async with app.app_context(_manifest()):
            await app.tools.run_tool("report_usage_and_redispatch", {})

    asyncio.run(run())
    [terminal] = spy_store.terminals
    assert _figures(terminal) == (15, 6, 0.25)


def test_a_run_that_reports_no_usage_writes_no_figures(pg: FakeVersioningPg, spy_store: _SpyStore):
    async def run():
        async with app.app_context(_manifest()):
            await app.tools.run_tool("leaf", {"city": "x"})

    asyncio.run(run())
    [terminal] = spy_store.terminals
    assert _figures(terminal) == (None, None, None)


def test_the_rows_id_is_deposited_for_the_dispatch_and_read_the_same_inside_a_nested_one(
    pg: FakeVersioningPg, spy_store: _SpyStore
):
    async def run():
        async with app.app_context(_manifest()):
            return await app.tools.run_tool("read_run", {})

    seen = asyncio.run(run())
    [start] = spy_store.starts
    assert seen == {"own": start["run_id"], "nested": start["run_id"]}


@pytest.fixture
def deployment_bind(monkeypatch) -> None:
    """The continuation frame binds the deployment's identity, as with access control off."""
    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.authz import execution

    monkeypatch.setattr(execution, "access_control_settings", lambda: AccessControlSettings(enable=False))


@pytest.mark.usefixtures("deployment_bind")
def test_a_reaction_inside_an_open_dispatch_names_that_dispatchs_row(pg: FakeVersioningPg, spy_store: _SpyStore):
    # The MCP shape: the reaction runs nested in the outermost dispatch, so its saves name that row.
    async def run():
        async with app.app_context(_manifest()):
            return await app.tools.run_tool("react_inside_this_dispatch", {})

    seen = asyncio.run(run())
    [start] = spy_store.starts
    assert seen == {"own": start["run_id"]}


@pytest.mark.usefixtures("deployment_bind")
def test_a_reaction_outside_any_dispatch_names_its_own_row(pg: FakeVersioningPg, spy_store: _SpyStore):
    # The HTTP shape: the reaction's dispatch is the outermost one and opens its own row.
    from tests.presets._run_index_fixtures import react_as_a_parked_run

    async def run():
        async with app.app_context(_manifest()):
            return await react_as_a_parked_run()

    seen = asyncio.run(run())
    [start] = spy_store.starts
    assert seen == {"own": start["run_id"]}


def test_resume_origin_deposit_reaches_the_start_row_through_run_tool(pg: FakeVersioningPg, spy_store: _SpyStore):
    # The lifecycle-correlation seam end-to-end: a preset dispatched under the
    # ambient ``resume_origin`` deposit (what the interactions continuation drive
    # lays around its ``run_tool`` re-entry) records that interaction id on its
    # START row; a plain dispatch records NULL.
    from tai42_skeleton.runs.chokepoint import resume_origin

    async def run():
        async with app.app_context(_manifest()):
            await _register("inner", "leaf", {"city": "paris"})
            with resume_origin("i-park-7"):
                assert await app.tools.run_tool("inner", {}) == {"city": "paris"}
            assert await app.tools.run_tool("inner", {}) == {"city": "paris"}

    asyncio.run(run())
    assert [s["interaction_id"] for s in spy_store.starts] == ["i-park-7", None]


def test_direct_dispatch_opens_a_root_and_populates_the_row_trace_id(pg: FakeVersioningPg, monkeypatch):
    # A DIRECT (no-ambient) preset dispatch through the real run_tool opens a trace ROOT
    # and the START row carries its trace id. No ``_safe_trace_id`` stub: the real ambient
    # probe reads the recording backend, so the root-open runs. This is the completeness
    # invariant at the in-process entrance — with a tracing backend active, the row is
    # born with a non-null trace_id (no linkless row).
    store = _SpyStore()
    monkeypatch.setattr(chokepoint, "component_store_configured", lambda _c: True)
    monkeypatch.setattr(chokepoint, "get_run_index_store", lambda: store)

    async def run():
        async with app.app_context(_manifest()):
            init_monitoring(RecordingMonitoring())
            try:
                await _register("inner", "leaf", {"city": "paris"})
                assert await app.tools.run_tool("inner", {}) == {"city": "paris"}
            finally:
                reset_monitoring()

    asyncio.run(run())
    assert store.starts[0]["trace_id"] == "trace-root"
