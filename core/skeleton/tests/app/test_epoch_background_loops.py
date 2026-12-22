"""The loop-affine background loops survive a reload: the marketplace advisories poll and
the conversations delivery sweep must still be running on the LIVE serving loop after an
epoch swap.

These drive ``reload_config`` (which collapses onto ``build_and_swap_epoch``) through the
reload gate exactly as production does. The two loops are (re)established by the post-swap
hook the primitive runs ON the serving loop after each swap, registered with the new epoch
so they retire with their generation. Test-local ``on_post_swap`` establishers call the
REAL ``advisories.start_poll`` / ``delivery_sweep.start_delivery_sweep`` so the actual poll and
sweep tasks are asserted — bypassing only the establishers' store-configured guards, which
are not the mechanism under test. The loops sleep on their (long) intervals, so neither touches
a store during the test.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.conversations import delivery_sweep as delivery_sweep_module
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace import advisories as advisories_module

from ._stored_config import stub_stored_config

pytestmark = pytest.mark.usefixtures("process_env_restored")


# The marketplace router is listed so the advisories operation stays served across the reload.
_MANIFEST = {"default_routers": "none", "routers_modules": ["tai42_skeleton.routers.marketplace"]}


def test_advisories_poll_and_delivery_sweep_survive_a_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    # The poll is enabled with a long interval so its task just sleeps; the sweep's default
    # interval is likewise well beyond the test, so neither loop reaches a store pass.
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_POLL", "true")
    monkeypatch.setenv("MARKETPLACE_ADVISORIES_INTERVAL_S", "3600")
    reset_all_settings()

    def _establish_poll() -> None:
        advisories_module.start_poll()

    def _establish_sweep() -> None:
        delivery_sweep_module.start_delivery_sweep()

    # Register the establishers on the post-swap hook so they run on the serving loop at
    # boot and after every swap — the exact seam the real router handlers use.
    app.lifecycle.on_post_swap(_establish_poll)
    app.lifecycle.on_post_swap(_establish_sweep)
    keys = [
        f"{_establish_poll.__module__}.{_establish_poll.__qualname__}",
        f"{_establish_sweep.__module__}.{_establish_sweep.__qualname__}",
    ]

    async def run() -> None:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            serving_loop = asyncio.get_running_loop()

            # Boot established both loops on the serving loop.
            poll_boot = advisories_module._poll_task
            sweep_boot = delivery_sweep_module._sweep_task
            assert poll_boot is not None
            assert not poll_boot.done()
            assert sweep_boot is not None
            assert not sweep_boot.done()
            assert poll_boot.get_loop() is serving_loop
            assert sweep_boot.get_loop() is serving_loop

            # Drive a REAL reload through the gate (collapses onto build_and_swap_epoch).
            stub_stored_config(monkeypatch, manifest=dict(_MANIFEST), env={"ACCESS_CONTROL_ENABLE": "false"})
            await reload_gate.run(app.admin.reload_config, reimports=True)

            # Both loops are STILL running after the reload — re-established as fresh tasks
            # on the SAME live (not-closed) serving loop the reload built and swapped on.
            poll_after = advisories_module._poll_task
            sweep_after = delivery_sweep_module._sweep_task
            assert poll_after is not None
            assert not poll_after.done()
            assert sweep_after is not None
            assert not sweep_after.done()
            assert not serving_loop.is_closed()
            assert poll_after.get_loop() is serving_loop
            assert sweep_after.get_loop() is serving_loop

            # The boot generation's loops were retired (cancelled) — no timer outlives its
            # epoch, and the fresh tasks are genuinely new.
            assert poll_after is not poll_boot
            assert sweep_after is not sweep_boot
            assert poll_boot.cancelled() or poll_boot.done()
            assert sweep_boot.cancelled() or sweep_boot.done()

            # Stop the live loops before leaving the context.
            await advisories_module.stop_poll()
            await delivery_sweep_module.stop_delivery_sweep()

    try:
        asyncio.run(run())
    finally:
        for key in keys:
            app._post_swap_handlers.pop(key, None)
        advisories_module._poll_task = None
        delivery_sweep_module._sweep_task = None
        reset_all_settings()
