"""The passes of one of the lifespan's interval loops, observed across real reloads of the process app."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import Sandbox
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate

from ._stored_config import stub_stored_config


async def run_reload(monkeypatch: pytest.MonkeyPatch, manifest: Mapping[str, Any], **env: str) -> None:
    """Run a real reload on ``manifest`` and the stored ``env``."""
    stub_stored_config(monkeypatch, manifest=dict(manifest), env={"ACCESS_CONTROL_ENABLE": "false", **env})
    await reload_gate.run(app.admin.reload_config, reimports=True)


class LoopPasses:
    """The passes of a loop: the provider live at each, the next one held on request, the ticks and their intervals."""

    def __init__(self) -> None:
        self.ticks = 0
        self.intervals: list[float] = []
        self.ran: list[Sandbox | None] = []
        self.hold_next = False
        self.holding = asyncio.Event()
        self.let_go = asyncio.Event()
        self.ended: list[str] = []

    async def record(self) -> None:
        """One pass's work."""
        self.ran.append(tai42_app.sandboxes.sandbox)
        if self.hold_next:
            self.hold_next = False
            self.holding.set()
            try:
                await self.let_go.wait()
            except asyncio.CancelledError:
                self.ended.append("cancelled")
                raise
            self.ended.append("finished")

    async def held(self) -> None:
        """Wait until the pass asked to hold is held."""
        await asyncio.wait_for(self.holding.wait(), timeout=WAIT_TIMEOUT_S)

    async def ticked(self, times: int = 3) -> None:
        """Wait until the loop went through ``times`` whole ticks more."""
        until = self.ticks + times + 1
        await self.reached(lambda: self.ticks >= until)

    async def reached(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not condition():
                await asyncio.sleep(0.005)


def fast_ticks(monkeypatch: pytest.MonkeyPatch, loop_module: ModuleType) -> LoopPasses:
    """Make the interval loop of ``loop_module`` tick fast, each interval it asked for recorded."""
    passes = LoopPasses()

    class _FastTicks:
        """The module's asyncio, its sleep a short one."""

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, seconds: float) -> None:
            passes.ticks += 1
            passes.intervals.append(seconds)
            await asyncio.sleep(0.01)

    monkeypatch.setattr(loop_module, "asyncio", _FastTicks())
    return passes
