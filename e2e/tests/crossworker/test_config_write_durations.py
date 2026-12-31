"""How long a config write takes, and how long it keeps a sibling replica's write waiting.

Each case prints its durations into the run's output. They depend on the host, so none is
asserted; what is asserted is that every timed write landed.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import yaml

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import await_succeeded, submit

pytestmark = pytest.mark.needs("mutable", "topology:replicas", "setting:config-provider:file")

# How long the background run holds the generation the first write retires, in seconds: under the
# default drain budget, so the drain waits for the run's end and never cuts it.
_RUN_SECONDS = 6.0


@pytest.fixture
def report(capsys: pytest.CaptureFixture[str]) -> Callable[[str], None]:
    """Print one line past the capture, into the run's own output."""

    def _print(line: str) -> None:
        with capsys.disabled():
            print(f"\nconfig write durations: {line}", flush=True)

    return _print


async def _timed_write(api: ApiClient, path: str, body: dict[str, Any]) -> tuple[float, float]:
    """Send one write and return when it was sent and when its answer came, on the monotonic clock."""
    sent = time.monotonic()
    answer: httpx.Response = await api.request_raw("POST", path, json=body, timeout=120.0, ready_deadline=120.0)
    answered = time.monotonic()
    assert answer.status_code == 200, answer.text
    return sent, answered


@pytest.mark.timeout(300)
async def test_the_duration_of_an_env_write_and_of_a_manifest_replace(
    replicas_stack: TaiStack, uniq: Callable[[str], str], report: Callable[[str], None]
) -> None:
    api = replicas_stack.api(port=replicas_stack.port_a)
    document = await api.get("/api/manifest/preserved")

    sent, answered = await _timed_write(api, "/api/config/env", {"env": {uniq("E2E_XW_TIMED").upper(): "1"}})
    report(f"POST /api/config/env {answered - sent:.3f} s")
    sent, answered = await _timed_write(api, "/api/manifest/replace", {"manifest_text": yaml.safe_dump(document)})
    report(f"POST /api/manifest/replace {answered - sent:.3f} s")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("run_in_flight", [False, True], ids=["idle", "run_in_flight"])
async def test_the_wait_of_a_write_on_a_sibling_started_while_the_first_is_under_way(
    replicas_stack: TaiStack, uniq: Callable[[str], str], report: Callable[[str], None], run_in_flight: bool
) -> None:
    api_a = replicas_stack.api(port=replicas_stack.port_a)
    api_b = replicas_stack.api(port=replicas_stack.port_b)
    first_key, second_key = uniq("E2E_XW_FIRST").upper(), uniq("E2E_XW_SECOND").upper()
    run_id = await submit(api_a, "e2e_sleep", {"seconds": _RUN_SECONDS}) if run_in_flight else None

    first = asyncio.create_task(_timed_write(api_a, "/api/config/env", {"env": {first_key: "1"}}))
    # One read on the sibling: the first write is on its way before the second is sent.
    await api_b.get("/api/config/env")
    second_sent, second_answered = await _timed_write(api_b, "/api/config/env", {"env": {second_key: "1"}})
    first_sent, first_answered = await first
    if run_id is not None:
        await await_succeeded(api_a, run_id)

    case = "with a background run in flight" if run_in_flight else "with no run in flight"
    report(
        f"{case}: the first write {first_answered - first_sent:.3f} s, the second sent "
        f"{second_sent - first_sent:.3f} s after it and answered in {second_answered - second_sent:.3f} s, "
        f"{second_answered - first_answered:.3f} s after the first's answer"
    )
    stored = (await api_a.get("/api/config/env"))["env"]
    assert {first_key, second_key} <= stored.keys()
