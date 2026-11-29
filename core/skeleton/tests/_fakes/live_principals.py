"""The owner-standing share read with every owner live, for a test whose owners' standing is not what it proves."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

import pytest


class LivePrincipals:
    """The principal guard's share read: every principal's row is there and enabled."""

    @asynccontextmanager
    async def principals_under_shared_guard(
        self, user_ids: Collection[str]
    ) -> AsyncIterator[dict[str, dict[str, Any]]]:
        yield {user_id: {"user_id": user_id, "disabled": False} for user_id in user_ids}


def every_owner_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read every owner's standing as live at the owned write."""
    monkeypatch.setattr("tai42_skeleton.ownership.standing.access_control_store", LivePrincipals)
