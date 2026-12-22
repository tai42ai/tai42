"""A fallen compute's removal is logged only where the call removed it."""

from __future__ import annotations

import logging

import pytest

from tai42_kit.sandbox import remove_fallen_compute


@pytest.mark.parametrize("removed", [True, False], ids=["this-call-removed-it", "already-gone"])
async def test_a_fallen_compute_s_removal_is_logged_only_where_this_call_removed_it(
    removed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async def _remove() -> bool:
        return removed

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        await remove_fallen_compute(_remove, owner="workspace ws-fallen", descriptor="c-1", why="its holder exited")

    expected = ["removed the compute c-1 of workspace ws-fallen, a compute that no longer stands: its holder exited"]
    assert caplog.messages == (expected if removed else [])
