"""The session of a workspace key is answered once no caller is creating or waking it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.sandbox import workspace_session
from tai42_skeleton.sandbox.workspace_session import settled_session


def _row(key: str, state: str) -> SimpleNamespace:
    return SimpleNamespace(workspace_key=key, state=state)


def _listing(monkeypatch: pytest.MonkeyPatch, *listings: list[Any]) -> list[list[Any]]:
    """Have the provider list ``listings`` one after the other; those not read yet are returned."""
    left = list(listings)

    async def list_sessions() -> list[Any]:
        return left.pop(0)

    provider = SimpleNamespace(list_sessions=list_sessions)
    sandboxes = SimpleNamespace(require_sandbox=lambda: provider)
    monkeypatch.setattr(workspace_session, "tai42_app", SimpleNamespace(sandboxes=sandboxes))
    monkeypatch.setattr(workspace_session, "_POLL_SECONDS", 0)
    return left


@pytest.mark.parametrize("state", ["running", "asleep"])
async def test_the_key_s_session_is_answered_at_the_first_read(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    mine = _row("mine", state)
    left = _listing(monkeypatch, [_row("other", "creating"), mine], [])
    assert await settled_session("mine") is mine
    assert left == [[]]


async def test_a_key_with_no_session_has_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _listing(monkeypatch, [_row("other", "running")])
    assert await settled_session("mine") is None


@pytest.mark.parametrize("ends_as", ["running", None])
async def test_a_session_being_created_is_read_again(monkeypatch: pytest.MonkeyPatch, ends_as: str | None) -> None:
    ended = [] if ends_as is None else [_row("mine", ends_as)]
    left = _listing(monkeypatch, [_row("mine", "creating")], [_row("mine", "creating")], ended)
    assert await settled_session("mine") is (ended[0] if ended else None)
    assert left == []
