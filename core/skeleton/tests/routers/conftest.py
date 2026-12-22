"""Router test wiring."""

from __future__ import annotations

import pytest

from tai42_skeleton.app import instance


@pytest.fixture
def emit(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every ``emit_list_changed`` kind the process app fires."""
    calls: list[str] = []

    async def spy(kind: str) -> None:
        calls.append(kind)

    monkeypatch.setattr(instance.app, "emit_list_changed", spy)
    return calls
