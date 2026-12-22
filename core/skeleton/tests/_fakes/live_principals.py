"""The owner-standing share read with every owner live, for a test whose owners' standing is not what it proves."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

import pytest


class _LiveShare:
    """A share of the principal guard's lock under which every principal's row is there and enabled."""

    connection = None

    async def read_principals(self, user_ids: Collection[str]) -> dict[str, dict[str, Any]]:
        return {user_id: {"user_id": user_id, "disabled": False} for user_id in user_ids}


class LivePrincipals:
    """The principal guard's share: every principal's row is there and enabled."""

    @asynccontextmanager
    async def shared_guard_txn(self, _user_ids: Collection[str]) -> AsyncIterator[_LiveShare]:
        yield _LiveShare()


async def _lock_nothing(_conn: object, _kind: str, _names: Collection[str]) -> None:
    return None


def every_owner_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read every owner's standing as live at the owned write, and lock no record."""
    monkeypatch.setattr("tai42_skeleton.ownership.standing.access_control_store", LivePrincipals)
    monkeypatch.setattr("tai42_skeleton.ownership.record_lock.access_control_store", LivePrincipals)
    monkeypatch.setattr("tai42_skeleton.ownership.record_lock.lock_owned_records", _lock_nothing)
