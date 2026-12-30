"""The session kind's registration: what it lists and shows of a session, and the two writes it refuses."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.ownership import OwnedRecord, OwnerRewrite
from tai42_contract.sessions import SESSION_KIND

from tai42_skeleton.sessions import ownership
from tai42_skeleton.sessions.ownership import session_registration

from .._fakes.caller_identity import bound_caller_identity

_RECORD = cast("OwnedRecord", SimpleNamespace(id="s-1"))


def test_the_session_kind_is_registered_as_one_never_shared() -> None:
    registration = session_registration()
    assert registration.kind is SESSION_KIND
    assert registration.list_by_sharee is None
    assert registration.write_sharing is None
    assert registration.share_route is None


async def test_the_named_sessions_of_an_owner_are_removed_whoever_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[tuple[str, str]] = []

    async def records_named(_names: Collection[str]) -> list[tuple[str, SimpleNamespace]]:
        owners = {"s-1": "p-owner", "s-2": "p-owner", "s-other": "p-other"}
        return [(session_id, SimpleNamespace(owner=owner)) for session_id, owner in owners.items()]

    async def remove(session_id: str, cause: str) -> None:
        removed.append((session_id, cause))

    monkeypatch.setattr(ownership, "_records_named", records_named)
    monkeypatch.setattr(ownership, "remove_session_now", remove)
    remove_with_owner = session_registration().remove_with_owner
    assert remove_with_owner is not None
    with bound_caller_identity(user_id="key-1", owner="p-admin"):
        assert await remove_with_owner("p-owner", ["s-1", "s-2", "s-gone", "s-other"]) == ["s-1", "s-2", "s-gone"]
    assert removed == [("s-1", "account_ended"), ("s-2", "account_ended")]


async def test_a_session_s_owner_is_never_rewritten() -> None:
    move = OwnerRewrite(name="s-1", owner="p-admin", transferred_by="p-admin", transferred_at=datetime.now(UTC))
    with pytest.raises(ValueError, match="a session's owner is never rewritten"):
        await session_registration().rewrite_owner(move, _RECORD)


async def test_a_session_s_enabled_is_never_written() -> None:
    with pytest.raises(ValueError, match="a session is enabled for its whole life"):
        await session_registration().write_enabled("s-1", _RECORD, False)


@pytest.mark.parametrize(
    ("caller", "listed"),
    [
        ({"user_id": "p-owner"}, ["s-1", "s-2"]),
        ({"user_id": "key-1", "owner": "p-owner"}, ["s-1"]),
        ({"user_id": "key-1", "owner": "p-owner", "principal_is_admin": True}, ["s-1", "s-2"]),
        ({"user_id": None}, ["s-1", "s-2"]),
    ],
)
async def test_a_restricted_key_lists_the_sessions_it_opened_alone(
    monkeypatch: pytest.MonkeyPatch, caller: dict[str, Any], listed: list[str]
) -> None:
    async def list_records(owner: str, *, key: str | None, state: None, agent: None) -> list[SimpleNamespace]:
        assert owner == "p-owner"
        opened_by = {"s-1": "key-1", "s-2": "key-2"}
        return [
            SimpleNamespace(id=name, owner=owner, enabled=True)
            for name, opener in opened_by.items()
            if key in (None, opener)
        ]

    monkeypatch.setattr(ownership, "list_records", list_records)
    with bound_caller_identity(**caller):
        assert [row.name for row in await session_registration().list_by_owner("p-owner")] == listed


def test_a_session_is_shown_by_its_template_s_name_and_the_moment_it_opened() -> None:
    opened_at = datetime(2026, 12, 4, 1, 5, tzinfo=timezone(timedelta(hours=2)))
    label = session_registration().label
    assert label is not None
    assert label(cast(Any, SimpleNamespace(agent="assistant", opened_at=opened_at))) == (
        "assistant · 2026-12-03 23:05 UTC"
    )
