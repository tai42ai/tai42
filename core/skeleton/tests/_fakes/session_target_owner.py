"""The session a conversation target names, as the target's ownership check reads its record."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tai42_skeleton.operations.conversations import target_reference


def sessions_owned_by(monkeypatch: pytest.MonkeyPatch, owner: str) -> None:
    """Every session id a conversation target names is a session of ``owner``."""

    async def read_record(session_id: str) -> SimpleNamespace:
        return SimpleNamespace(id=session_id, owner=owner)

    monkeypatch.setattr(target_reference, "read_record", read_record)
