"""The ``sandbox_profiles`` backup section: what each import mode does with a row, and a row that is no profile."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.sandbox_profiles import SandboxProfile

from tai42_skeleton.sandbox_profiles import backup
from tai42_skeleton.sandbox_profiles.backup import export_sandbox_profiles, import_sandbox_profiles

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _profile(name: str, **fields: Any) -> SandboxProfile:
    return SandboxProfile.model_validate(
        {"name": name, "owner": "alice", "idle_seconds": 60, "created_at": NOW, "updated_at": NOW, **fields}
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, SandboxProfile]:
    """The profiles that stand: the deployment's default."""
    profiles = {"default": _profile("default", owner="deployment", visibility="shared", shared_with="*")}

    async def list_profiles() -> list[SandboxProfile]:
        return list(profiles.values())

    async def create_profile(profile: SandboxProfile) -> SandboxProfile | None:
        if profile.name in profiles:
            return None
        profiles[profile.name] = profile
        return profile

    async def replace_profile(profile: SandboxProfile) -> None:
        profiles[profile.name] = profile

    monkeypatch.setattr(backup, "list_profiles", list_profiles)
    monkeypatch.setattr(backup, "create_profile", create_profile)
    monkeypatch.setattr(backup, "replace_profile", replace_profile)
    return profiles


def _payload(*profiles: SandboxProfile) -> dict[str, Any]:
    return {"profiles": [profile.model_dump(mode="json") for profile in profiles]}


async def test_the_export_holds_every_profile_whoever_owns_it(stored: dict[str, SandboxProfile]) -> None:
    stored["small"] = small = _profile("small", network="none", cpu=0.5)

    assert await export_sandbox_profiles() == _payload(stored["default"], small)


async def test_skip_keeps_a_name_that_stands_and_overwrite_writes_the_backup_s(
    stored: dict[str, SandboxProfile],
) -> None:
    kept = stored["default"]
    archived, small = kept.rewritten({"idle_seconds": 5}), _profile("small", disk_class="a class of no provider")

    skipped = await import_sandbox_profiles(_payload(archived, small), "skip")

    assert (skipped.created, skipped.updated, skipped.details) == (1, 0, {"skipped_existing": 1})
    assert stored == {"default": kept, "small": small}

    overwritten = await import_sandbox_profiles(_payload(archived, small), "overwrite")

    assert (overwritten.created, overwritten.updated, overwritten.details) == (0, 2, {"skipped_existing": 0})
    assert stored == {"default": archived, "small": small}


async def test_a_row_that_is_no_profile_is_reported_and_the_rest_are_restored(
    stored: dict[str, SandboxProfile],
) -> None:
    payload = _payload(_profile("bad"), _profile("small"))
    payload["profiles"][0]["idle_seconds"] = 0

    report = await import_sandbox_profiles({"profiles": [*payload["profiles"], 7]}, "skip")

    assert (report.created, report.skipped) == (1, 2)
    assert report.errors[0] == "sandbox profile 'bad': idle_seconds: Input should be greater than 0"
    assert report.errors[1].startswith("sandbox profile None: ")
    assert sorted(stored) == ["default", "small"]


@pytest.mark.parametrize("payload", [{}, {"profiles": {}}])
async def test_a_section_without_its_list_is_refused(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="must hold 'profiles' as a list"):
        await import_sandbox_profiles(payload)
