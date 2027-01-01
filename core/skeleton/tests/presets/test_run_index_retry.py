"""One run-index row per logical call at the ``run_tool`` bind path, however many attempts the call took.

The manifest importer re-imports the fixtures module on every ``start()`` (it
pops managed modules from ``sys.modules``), so the LIVE module instance — the
one whose decorators registered and whose ``calls`` counter the tool body
appends to — is read back through ``sys.modules`` inside the app context, never
through a top-level import of this test module.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.run_index_store import RecordingRunIndexStore
from ..versioning.conftest import FakeVersioningPg
from .conftest import register_deployment_preset

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform")

_FIXTURES_MODULE = "tests.presets._retry_fixtures"

_MANIFEST = {
    "tools": [{"title": "fx", "module": _FIXTURES_MODULE, "include": ["flaky_fetch"]}],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


def _live_calls() -> list[str]:
    """The LIVE fixtures module's per-body-invocation counter (see the module
    docstring on why this goes through ``sys.modules``)."""
    return sys.modules[_FIXTURES_MODULE].calls


def test_retried_preset_dispatch_is_one_run_row(versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore):
    async def run() -> int:
        async with app.app_context(_manifest()):
            await register_deployment_preset("flaky_preset", "flaky_fetch", {"city": "paris"})
            result = await app.tools.run_tool("flaky_preset", {})
            assert result == {"city": "paris", "attempts": 2}
            return len(_live_calls())

    body_calls = asyncio.run(run())
    # Two attempts, ONE logical dispatch: one START row, one SUCCESS terminal.
    assert body_calls == 2
    assert [s["preset_name"] for s in spy_store.starts] == ["flaky_preset"]
    assert [t["outcome"] for t in spy_store.terminals] == ["success"]


def test_exhausted_preset_dispatch_is_one_error_row(versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore):
    async def run() -> int:
        async with app.app_context(_manifest()):
            await register_deployment_preset("doomed_preset", "flaky_fetch", {"city": "x", "fail_times": 99})
            with pytest.raises(ConnectionError):
                await app.tools.run_tool("doomed_preset", {})
            return len(_live_calls())

    body_calls = asyncio.run(run())
    assert body_calls == 2
    assert [s["preset_name"] for s in spy_store.starts] == ["doomed_preset"]
    assert [t["outcome"] for t in spy_store.terminals] == ["error"]


def test_direct_base_tool_dispatch_retries_as_one_run_row_recording_each_attempt(
    versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore
):
    async def run() -> int:
        async with app.app_context(_manifest()):
            result = await app.tools.run_tool("flaky_fetch", {"city": "y"})
            assert result == {"city": "y", "attempts": 2}
            return len(_live_calls())

    body_calls = asyncio.run(run())
    assert body_calls == 2
    assert [s["preset_name"] for s in spy_store.starts] == [None]
    assert [t["outcome"] for t in spy_store.terminals] == ["success"]
    assert [a["outcome"] for a in spy_store.terminals[0]["attempts"]] == ["error", "success"]


def test_a_preset_whose_arguments_are_refused_is_run_once_and_recorded_as_run(
    versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore
):
    async def run() -> list[str]:
        async with app.app_context(_manifest()):
            await register_deployment_preset("fixed_preset", "flaky_fetch", {"city": "paris"})
            with pytest.raises(ToolArgumentsRefusedError):
                await app.tools.run_tool("fixed_preset", {"nobody_s": 1})
            return list(_live_calls())

    assert asyncio.run(run()) == []
    recorded = [(attempt["state"], attempt["retried"]) for attempt in spy_store.terminals[-1]["attempts"]]
    assert recorded == [("ran", False)]
