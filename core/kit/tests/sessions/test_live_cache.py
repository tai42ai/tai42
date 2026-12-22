"""The live handle cache: a handle is used only while its ledger row reads ``running``."""

from __future__ import annotations

from typing import cast

import pytest
from tai42_contract.sandbox import SandboxSession

from tai42_kit.sessions.live_cache import drop_handle, keep_handle, live_handle


class _Handle:
    def __init__(self, handle_id: str) -> None:
        self.id = handle_id


def _ledger(states: dict[str, str | None]):  # type: ignore[no-untyped-def]
    async def state(sandbox_session_id: str) -> str | None:
        return states.get(sandbox_session_id)

    return state


@pytest.fixture(autouse=True)
def _empty() -> None:
    drop_handle("s-1")


async def test_a_cached_handle_is_served_while_its_row_runs() -> None:
    handle = cast("SandboxSession", _Handle("row-1"))
    keep_handle("s-1", handle)
    assert await live_handle("s-1", "row-1", _ledger({"row-1": "running"})) is handle


@pytest.mark.parametrize("state", ["asleep", "creating", None])
async def test_a_row_not_running_drops_the_handle(state: str | None) -> None:
    keep_handle("s-1", cast("SandboxSession", _Handle("row-1")))
    assert await live_handle("s-1", "row-1", _ledger({"row-1": state})) is None
    assert await live_handle("s-1", "row-1", _ledger({"row-1": "running"})) is None


async def test_a_handle_of_another_row_is_dropped() -> None:
    keep_handle("s-1", cast("SandboxSession", _Handle("row-old")))
    assert await live_handle("s-1", "row-new", _ledger({"row-new": "running"})) is None
