"""The sandbox profiles' table and registration on a REAL Postgres.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Json
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE, SandboxProfile
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.sandbox_profiles.backup import export_sandbox_profiles, import_sandbox_profiles
from tai42_skeleton.sandbox_profiles.ownership import sandbox_profile_registration, stored_profile
from tai42_skeleton.sandbox_profiles.store import (
    create_profile,
    delete_profile,
    edit_profile,
    list_profiles,
    read_profile,
)

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
async def profiles() -> AsyncIterator[None]:
    """``big`` and ``small`` of alice and ``theirs`` of bob beside the seeded default, removed after the test."""
    require_real_pg("the real table and its seed")
    reset_all_settings()
    await apply_platform_chains()
    for name, owner in (("big", "alice"), ("small", "alice"), ("theirs", "bob")):
        await execute_store_sql(
            "INSERT INTO sandbox_profiles (name, network, cpu, memory_mb, disk_class, idle_seconds, ownership) "
            "VALUES (%s, 'none', 0.5, 512, 'fast', 60, %s)",
            (name, Json({"owner": owner, "runs_as": "k-1", "runs_as_fingerprint": "f-1"})),
        )
    yield
    await execute_store_sql("DELETE FROM sandbox_profiles WHERE name <> %s", (DEFAULT_SANDBOX_PROFILE,))
    await execute_store_sql(
        "UPDATE sandbox_profiles SET idle_seconds = 1800 WHERE name = %s", (DEFAULT_SANDBOX_PROFILE,)
    )


async def test_the_seeded_default_is_the_deployment_s_and_everyone_s() -> None:
    default = await stored_profile(DEFAULT_SANDBOX_PROFILE)

    assert (default.owner, default.shared_with, default.enabled) == (DEPLOYMENT_PRINCIPAL, "*", True)
    assert (default.network, default.cpu, default.memory_mb, default.disk_class) == (None, None, None, None)
    assert default.idle_seconds == 1800


async def test_a_profile_is_read_whole_and_the_list_is_in_name_order() -> None:
    small = await read_profile("small")

    assert small is not None
    assert (small.network, small.cpu, small.memory_mb, small.disk_class, small.idle_seconds) == (
        "none",
        0.5,
        512,
        "fast",
        60,
    )
    assert [profile.name for profile in await list_profiles()] == ["big", DEFAULT_SANDBOX_PROFILE, "small", "theirs"]
    assert await read_profile("nothing") is None


async def test_a_change_of_owner_moves_the_profile_and_empties_the_key_it_runs_as() -> None:
    before = await stored_profile("small")
    moved_at = datetime.now(UTC)

    await sandbox_profile_registration().rewrite_owner(
        OwnerRewrite(name="small", owner="bob", transferred_by="root", transferred_at=moved_at), before
    )

    assert await stored_profile("small") == before.rewritten(
        {
            "owner": "bob",
            "transferred_by": "root",
            "transferred_at": moved_at,
            "runs_as": None,
            "runs_as_fingerprint": None,
        }
    )


async def test_a_share_writes_the_sharing_alone() -> None:
    registration = sandbox_profile_registration()
    before = await stored_profile("small")
    assert registration.write_sharing is not None
    assert registration.list_by_sharee is not None

    await registration.write_sharing("small", before, ["bob"])

    assert await stored_profile("small") == before.reshared(["bob"])
    assert await registration.list_by_sharee("bob") == ["small"]


async def test_an_ended_owner_s_profiles_go_and_another_s_stays() -> None:
    gone = await stored_profile("big")
    remove = sandbox_profile_registration().remove_with_owner
    assert remove is not None

    assert await remove("alice", ["big", "absent", "theirs"]) == ["big", "absent"]

    assert [profile.name for profile in await list_profiles()] == [DEFAULT_SANDBOX_PROFILE, "small", "theirs"]
    with pytest.raises(RecordOutOfReachError):
        await sandbox_profile_registration().write_enabled("big", gone, False)


async def test_a_created_profile_is_stored_whole_and_a_name_that_stands_is_not_written_over() -> None:
    small = await stored_profile("small")
    named = small.rewritten({"name": "Other-1", "owner": "bob", "shared_with": ["alice"], "visibility": "shared"})

    created = await create_profile(named)

    assert created is not None
    assert created == await read_profile("Other-1")
    dates = {"created_at": created.created_at, "updated_at": created.updated_at}
    assert created == named.rewritten(dates)
    assert await create_profile(small.rewritten({"idle_seconds": 5})) is None
    assert await stored_profile("small") == small


async def test_an_edit_writes_the_fields_given_alone() -> None:
    before = await stored_profile("small")

    edited = await edit_profile("small", {"cpu": None, "idle_seconds": 90})

    assert edited is not None
    assert edited.updated_at > before.updated_at
    assert edited == before.rewritten({"cpu": None, "idle_seconds": 90, "updated_at": edited.updated_at})
    assert await stored_profile("small") == edited
    assert await edit_profile("nothing", {"idle_seconds": 90}) is None


async def test_a_delete_says_whether_the_profile_stood() -> None:
    assert await delete_profile("small") is True
    assert await delete_profile("small") is False
    assert await read_profile("small") is None


def _undated(profile: SandboxProfile) -> dict[str, object]:
    return profile.model_dump(exclude={"created_at", "updated_at"})


async def test_the_section_restores_what_is_gone_and_overwrites_what_stands_the_default_among_them() -> None:
    small, default = await stored_profile("small"), await stored_profile(DEFAULT_SANDBOX_PROFILE)
    payload = json.loads(json.dumps(await export_sandbox_profiles()))
    await delete_profile("small")
    await edit_profile(DEFAULT_SANDBOX_PROFILE, {"idle_seconds": 60})

    skipped = await import_sandbox_profiles(payload, "skip")

    assert (skipped.created, skipped.updated, skipped.details["skipped_existing"]) == (1, 0, 3)
    assert _undated(await stored_profile("small")) == _undated(small)
    assert (await stored_profile(DEFAULT_SANDBOX_PROFILE)).idle_seconds == 60

    overwritten = await import_sandbox_profiles(payload, "overwrite")

    assert (overwritten.created, overwritten.updated, overwritten.errors) == (0, 4, [])
    restored = await stored_profile(DEFAULT_SANDBOX_PROFILE)
    assert (_undated(restored), restored.created_at) == (_undated(default), default.created_at)
