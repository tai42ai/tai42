"""The runs-index single-row invariant under the retry policy, at the real
``run_tool`` bind path.

A retried dispatch is ONE logical run: the retry loop sits INSIDE the runs-index
chokepoint (and inside the preset attribution stamp), so however many attempts a
policy takes, the run enumerates as exactly one row whose terminal outcome is
the FINAL result. Also proves a preset-backed tool inherits its base tool's
declared policy through the dispatch seam's parent walk.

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
from tai42_contract.channels import ChannelDeliveryError

import tai42_skeleton.tools.retry as retry_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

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


@pytest.fixture
def no_sleep(monkeypatch) -> list[float]:
    recorded: list[float] = []

    async def _capture(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(retry_module, "_sleep", _capture)
    return recorded


def test_retried_preset_dispatch_is_one_run_row(
    versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore, no_sleep
):
    async def run() -> int:
        async with app.app_context(_manifest()):
            await register_deployment_preset("flaky_preset", "flaky_fetch", {"city": "paris"})
            # The preset declared no policy of its own: the base tool's rides
            # along (the preset runs the same body with baked constants).
            result = await app.tools.run_tool("flaky_preset", {})
            assert result == {"city": "paris", "attempts": 3}
            return len(_live_calls())

    body_calls = asyncio.run(run())
    # Three attempts, ONE logical dispatch: one START row, one SUCCESS terminal.
    assert body_calls == 3
    assert [s["preset_name"] for s in spy_store.starts] == ["flaky_preset"]
    assert [t["outcome"] for t in spy_store.terminals] == ["success"]
    assert len(no_sleep) == 2


def test_exhausted_preset_dispatch_is_one_error_row(
    versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore, no_sleep
):
    async def run() -> int:
        async with app.app_context(_manifest()):
            # More failures than the 3-attempt budget: the last error escapes.
            await register_deployment_preset("doomed_preset", "flaky_fetch", {"city": "x", "fail_times": 99})
            with pytest.raises(ChannelDeliveryError):
                await app.tools.run_tool("doomed_preset", {})
            return len(_live_calls())

    body_calls = asyncio.run(run())
    assert body_calls == 3
    assert [s["preset_name"] for s in spy_store.starts] == ["doomed_preset"]
    assert [t["outcome"] for t in spy_store.terminals] == ["error"]


def test_direct_base_tool_dispatch_retries_as_one_run_row_recording_each_attempt(
    versioning_pg: FakeVersioningPg, spy_store: RecordingRunIndexStore, no_sleep
):
    async def run() -> int:
        async with app.app_context(_manifest()):
            # A plain (non-preset) tool call: retried under its declared policy, one row.
            result = await app.tools.run_tool("flaky_fetch", {"city": "y"})
            assert result == {"city": "y", "attempts": 3}
            return len(_live_calls())

    body_calls = asyncio.run(run())
    assert body_calls == 3
    assert [s["preset_name"] for s in spy_store.starts] == [None]
    assert [t["outcome"] for t in spy_store.terminals] == ["success"]
    assert [a["outcome"] for a in spy_store.terminals[0]["attempts"]] == ["error", "error", "success"]
