"""The fixture of the conversion tests: the platform converting a place's files."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from ._converting import Rig, converting


@pytest.fixture
async def rig(
    monkeypatch: pytest.MonkeyPatch,
    preset_use_admitted: None,
    every_preset_has_an_owner: None,
    preset_manager_restored: None,
) -> AsyncIterator[Rig]:
    """The rig converting as ``alice``."""
    async with converting(monkeypatch) as served:
        yield served
