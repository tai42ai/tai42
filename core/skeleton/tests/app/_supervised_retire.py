"""A background run enrolled with the live generation, the bus-delivered reload that retires that generation, and
the reason the retire cancels the run with."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from tests._fakes.rebuild import empty_manifest, no_rebuild

from tai42_skeleton.app.epoch import current_epoch
from tai42_skeleton.app.epoch_build import build_and_swap_epoch
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.config.deployment_env import DeploymentOwnership

from ._boot_generation import serve_sentinel

RETIRE_REASON = "the serving epoch was retired by a config apply before the tool-run completed"


async def bus_delivered_reload(drain_deadline: float) -> None:
    """A reload delivered over the bus: no request of its own holds the gate while it retires."""
    async with reload_gate.synchronized():
        await build_and_swap_epoch(
            {},
            ownership=DeploymentOwnership(),
            read_manifest=empty_manifest,
            rebuild=no_rebuild,
            build_serving_app=serve_sentinel("new-app"),
            drain_deadline=drain_deadline,
        )


def supervised(body: Callable[[], Coroutine[Any, Any, None]]) -> asyncio.Task[None]:
    """Run ``body`` as a background run enrolled with the live generation, as the submit door enrolls one."""
    from tai42_skeleton.operations.tool_runs.in_flight import _discard_supervisor, _enroll_supervisor

    run = spawn_root_task(body())
    _enroll_supervisor(run, current_epoch().number)
    run.add_done_callback(_discard_supervisor)
    return run
