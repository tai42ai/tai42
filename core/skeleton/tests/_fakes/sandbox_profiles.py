"""The sandbox profiles a test's records name, read by name in place of the store."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.sandbox_profiles import SandboxProfile

from tai42_skeleton.sandbox_profiles import resolve

_MADE_AT = datetime(2030, 1, 1, tzinfo=UTC)


def profile_of(name: str, *, owner: str, **fields: Any) -> SandboxProfile:
    """The profile ``name`` of ``owner``, private and idle after a minute unless ``fields`` say otherwise."""
    made = {"idle_seconds": 60, "created_at": _MADE_AT, "updated_at": _MADE_AT}
    return SandboxProfile.model_validate({"name": name, "owner": owner, **made, **fields})


def stand_profiles(monkeypatch: pytest.MonkeyPatch, *profiles: SandboxProfile) -> dict[str, SandboxProfile]:
    """Stand ``profiles`` beside the deployment's ``default``; answers them by name, read at each use."""
    default = profile_of("default", owner="deployment", visibility="shared", shared_with="*", idle_seconds=1800)
    standing = {profile.name: profile for profile in (default, *profiles)}

    async def read_profile(name: str) -> SandboxProfile | None:
        return standing.get(name)

    monkeypatch.setattr(resolve, "read_profile", read_profile)
    return standing
