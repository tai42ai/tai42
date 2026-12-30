"""A sandbox profile's one read into a session: whose reach it is read in, and what it refuses."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.sandbox_profiles import SandboxProfile

from tai42_skeleton.ownership import check
from tai42_skeleton.sandbox_profiles import resolve
from tai42_skeleton.sandbox_profiles.resolve import resolve_sandbox_profile

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _profile(name: str, **fields: Any) -> SandboxProfile:
    return SandboxProfile.model_validate(
        {"name": name, "owner": "alice", "idle_seconds": 60, "created_at": NOW, "updated_at": NOW, **fields}
    )


@pytest.fixture(autouse=True)
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, SandboxProfile]:
    """The profiles that stand, the ownership rule on and every role reading ``sandbox`` alone."""
    everyone = {"visibility": "shared", "shared_with": "*"}
    profiles = {
        "default": _profile("default", owner="deployment", **everyone),
        "small": _profile("small"),
        "off": _profile("off", enabled=False),
    }

    async def read_profile(name: str) -> SandboxProfile | None:
        return profiles.get(name)

    async def readable(_principal: str, tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"sandbox"}

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(resolve, "read_profile", read_profile)
    monkeypatch.setattr(check, "principal_readable_feature_tags", readable)
    return profiles


async def test_a_record_naming_no_profile_runs_under_the_default(stored: dict[str, SandboxProfile]) -> None:
    assert await resolve_sandbox_profile(None, owner="bob") is stored["default"]


async def test_the_profile_is_read_in_the_owner_s_reach_whoever_acts(stored: dict[str, SandboxProfile]) -> None:
    with bound_caller_identity("bob"):
        assert await resolve_sandbox_profile("small", owner="alice") is stored["small"]
    with (
        bound_caller_identity("alice"),
        pytest.raises(RecordOutOfReachError, match=r"^sandbox profile small is not yours or does not exist$"),
    ):
        await resolve_sandbox_profile("small", owner="bob")


async def test_a_disabled_profile_is_refused_to_its_owner_too() -> None:
    with pytest.raises(RecordDisabledError, match=r"^sandbox profile off is disabled$"):
        await resolve_sandbox_profile("off", owner="alice")


async def test_a_deleted_profile_reads_as_gone() -> None:
    with pytest.raises(HeldNameGoneError, match=r"^sandbox profile old does not exist \(deleted\)$"):
        await resolve_sandbox_profile("old", owner="alice")
