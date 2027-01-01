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

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_result

pytestmark = pytest.mark.needs("mutable", "files", "topology:replicas", "setting:config-provider:file")

# How long the tool call holds the generation the first write retires, in seconds: past the first
# write's build, and under the default drain budget, so the drain waits for the call's end.
_CALL_SECONDS = 6.0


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
    manifest_file = replicas_stack.config_dir / "manifest.yml"

    sent, answered = await _timed_write(api, "/api/config/env", {"env": {uniq("E2E_XW_TIMED").upper(): "1"}})
    report(f"POST /api/config/env {answered - sent:.3f} s")
    sent, answered = await _timed_write(
        api, "/api/manifest/replace", {"manifest_text": manifest_file.read_text(encoding="utf-8")}
    )
    report(f"POST /api/manifest/replace {answered - sent:.3f} s")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("call_in_flight", [False, True], ids=["idle", "call_in_flight"])
async def test_the_wait_of_a_write_on_a_sibling_started_while_the_first_is_under_way(
    replicas_stack: TaiStack, uniq: Callable[[str], str], report: Callable[[str], None], call_in_flight: bool
) -> None:
    api_a = replicas_stack.api(port=replicas_stack.port_a)
    api_b = replicas_stack.api(port=replicas_stack.port_b)
    first_key, second_key = uniq("E2E_XW_FIRST").upper(), uniq("E2E_XW_SECOND").upper()
    # Sent with the first write, which builds for seconds before it retires the generation the call runs on.
    call = asyncio.create_task(run_result(api_a, "e2e_sleep", {"seconds": _CALL_SECONDS})) if call_in_flight else None
    first = asyncio.create_task(_timed_write(api_a, "/api/config/env", {"env": {first_key: "1"}}))
    # One read on the sibling: the first write is on its way before the second is sent.
    await api_b.get("/api/config/env")
    second_sent, second_answered = await _timed_write(api_b, "/api/config/env", {"env": {second_key: "1"}})
    first_sent, first_answered = await first
    if call is not None:
        assert await call == "slept"

    case = "with a tool call in flight" if call_in_flight else "with no call in flight"
    report(
        f"{case}: the first write {first_answered - first_sent:.3f} s, the second sent "
        f"{second_sent - first_sent:.3f} s after it and answered in {second_answered - second_sent:.3f} s, "
        f"{second_answered - first_answered:.3f} s after the first's answer"
    )
    stored = (await api_a.get("/api/config/env"))["env"]
    assert {first_key, second_key} <= stored.keys()
