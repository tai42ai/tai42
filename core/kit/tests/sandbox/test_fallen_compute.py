"""A fallen compute's removal is logged only where the call removed it, and a failed one is returned."""

from __future__ import annotations

import logging

import pytest
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox import remove_fallen_compute


@pytest.mark.parametrize("removed", [True, False], ids=["this-call-removed-it", "already-gone"])
async def test_a_fallen_compute_s_removal_is_logged_only_where_this_call_removed_it(
    removed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async def _remove() -> bool:
        return removed

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        failure = await remove_fallen_compute(
            _remove, owner="workspace ws-fallen", descriptor="c-1", why="its holder exited"
        )

    assert failure is None
    expected = ["removed the compute c-1 of workspace ws-fallen, a compute that no longer stands: its holder exited"]
    assert caplog.messages == (expected if removed else [])


async def test_a_fallen_compute_s_failed_removal_is_returned_naming_the_compute_and_not_logged_as_made(
    caplog: pytest.LogCaptureFixture,
) -> None:
    refused = SandboxError("engine refused")

    async def _remove() -> bool:
        raise refused

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        failure = await remove_fallen_compute(
            _remove, owner="workspace ws-fallen", descriptor="c-1", why="its holder exited"
        )

    assert failure is refused
    assert refused.__notes__ == ["the compute c-1 of workspace ws-fallen no longer stands: its holder exited"]
    assert caplog.messages == []
