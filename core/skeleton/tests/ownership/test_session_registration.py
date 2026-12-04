"""The session kind's registration refuses the two writes a session never takes: its owner's and its ``enabled``."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.ownership import OwnerRewrite
from tai42_contract.sessions import SESSION_KIND

from tai42_skeleton.sessions.ownership import session_registration


def test_the_session_kind_is_registered_with_no_removal_of_its_own() -> None:
    registration = session_registration()
    assert registration.kind is SESSION_KIND
    assert registration.remove_with_owner is None


async def test_a_session_s_owner_is_never_rewritten() -> None:
    move = OwnerRewrite(name="s-1", owner="p-admin", transferred_by="p-admin", transferred_at=datetime.now(UTC))
    with pytest.raises(ValueError, match="a session's owner is never rewritten"):
        await session_registration().rewrite_owner(move)


async def test_a_session_s_enabled_is_never_written() -> None:
    with pytest.raises(ValueError, match="a session is enabled for its whole life"):
        await session_registration().write_enabled("s-1", False)
