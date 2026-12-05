"""A drain probe as the config-profile suites run it: a background backend job that records a
``started`` and a ``done`` marker under its key, each carrying the pid that wrote it."""

from __future__ import annotations

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import decoded_records, record_values
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import submit
from tai42_e2e.waiting import wait_for


async def start_drain_probe(stack: TaiStack, api: ApiClient, tool_name: str, key: str, *, seconds: float) -> int:
    """Submit the probe ``tool_name`` recording under ``key``, wait until it reports in flight, and
    return the pid that started it."""
    await submit(api, tool_name, {"key": key, "seconds": seconds})
    wait_for(
        lambda: "started" in record_values(stack, key),
        deadline=30.0,
        message="the backend job never reported it was in-flight",
    )
    return decoded_records(stack, key)[0]["pid"]


def wait_drain_probe_done_pids(stack: TaiStack, key: str, *, message: str) -> list[int]:
    """Wait for the probe's ``done`` marker under ``key`` and return the pid of each ``done`` marker."""
    wait_for(lambda: "done" in record_values(stack, key), deadline=90.0, message=message)
    return [record["pid"] for record in decoded_records(stack, key) if record["value"] == "done"]
