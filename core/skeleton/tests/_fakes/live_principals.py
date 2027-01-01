"""Every principal live, for a test whose owners' standing or sharees are not what it proves.

The owner-standing share read answers every owner enabled, a share's named principals all exist, and every
member shares with everyone.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tai42_skeleton.operations.limits.defaults import PersonSettingsDefaults
from tai42_skeleton.operations.limits.effective import EffectiveLimits, values_in_effect
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.ownership.transfer_rows import TransferRow


class _LiveShare:
    """A share of the principal guard's lock under which every principal's row is there and enabled."""

    connection = None

    async def read_principals(self, user_ids: Collection[str]) -> dict[str, dict[str, Any]]:
        return {user_id: {"user_id": user_id, "disabled": False} for user_id in user_ids}


class LivePrincipals:
    """The principals' store: every principal's row is there and enabled."""

    @asynccontextmanager
    async def shared_guard_txn(self, _user_ids: Collection[str]) -> AsyncIterator[_LiveShare]:
        yield _LiveShare()

    async def principal_policies(self, user_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {user_id: {} for user_id in user_ids}


async def _lock_nothing(_conn: object, _kind: str, _names: Collection[str]) -> None:
    return None


async def _no_unlanded_transfers(_conn: object, _kind: str, _names: Collection[str]) -> list[TransferRow]:
    return []


async def _default_limits(principal_id: str) -> EffectiveLimits:
    return EffectiveLimits(
        person=Person(key=principal_id, principal_ids=(principal_id,)),
        values=values_in_effect(PersonLimitsOverride(), PersonSettingsDefaults()),
    )


def every_owner_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read every owner's standing as live at the owned write, let it share with whom it names, and lock no record;
    no record has a transfer to settle."""
    monkeypatch.setattr("tai42_skeleton.ownership.check.access_control_store", LivePrincipals)
    monkeypatch.setattr("tai42_skeleton.operations.limits.effective.effective_limits", _default_limits)
    monkeypatch.setattr("tai42_skeleton.ownership.standing.access_control_store", LivePrincipals)
    monkeypatch.setattr("tai42_skeleton.ownership.record_lock.access_control_store", LivePrincipals)
    monkeypatch.setattr("tai42_skeleton.ownership.record_lock.lock_owned_records", _lock_nothing)
    monkeypatch.setattr("tai42_skeleton.jq_library.backup.lock_owned_records", _lock_nothing)
    monkeypatch.setattr("tai42_skeleton.states.configuration_restore.lock_owned_records", _lock_nothing)
    monkeypatch.setattr("tai42_skeleton.ownership.transfer_settle.unlanded_transfers_on", _no_unlanded_transfers)
