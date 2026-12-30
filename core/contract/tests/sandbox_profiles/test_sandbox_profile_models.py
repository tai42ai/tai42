"""The sandbox profile's record: the law of its name, the bounds of its limits, and what its view leaves out."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.ownership import OwnershipLevel
from tai42_contract.sandbox_profiles import (
    DEFAULT_SANDBOX_PROFILE,
    SANDBOX_PROFILE_KIND,
    ProfileView,
    SandboxProfile,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _profile(**fields: Any) -> SandboxProfile:
    return SandboxProfile.model_validate(
        {"name": "small", "owner": "alice", "idle_seconds": 60, "created_at": NOW, "updated_at": NOW, **fields}
    )


def test_the_kind_is_a_team_thing_named_in_two_words():
    assert SANDBOX_PROFILE_KIND.level is OwnershipLevel.TEAM
    assert SANDBOX_PROFILE_KIND.key == "sandbox-profiles"
    assert (SANDBOX_PROFILE_KIND.noun.one, SANDBOX_PROFILE_KIND.noun.many) == ("sandbox profile", "sandbox profiles")


def test_a_profile_sets_only_its_idle_time():
    profile = _profile()

    assert profile.description == ""
    assert (profile.network, profile.cpu, profile.memory_mb, profile.disk_class) == (None, None, None, None)


@pytest.mark.parametrize("name", [DEFAULT_SANDBOX_PROFILE, "a", "Big_box-2", "x" * 64])
def test_a_lawful_name_is_kept(name: str):
    assert _profile(name=name).name == name


@pytest.mark.parametrize("name", ["", "a b", "a/b", "a.b", "é", "small\n", "x" * 65])
def test_an_unlawful_name_is_refused_with_the_law(name: str):
    with pytest.raises(
        ValidationError, match=re.escape(f"sandbox profile name {name} must match ^[A-Za-z0-9_-]{{1,64}}$")
    ):
        _profile(name=name)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("cpu", 0),
        ("cpu", float("inf")),
        ("memory_mb", 0),
        ("memory_mb", 1.5),
        ("disk_class", ""),
        ("idle_seconds", 0),
        ("idle_seconds", None),
        ("network", "open"),
    ],
)
def test_a_limit_out_of_its_bounds_is_refused(field: str, value: object):
    with pytest.raises(ValidationError) as refused:
        _profile(**{field: value})

    assert refused.value.errors()[0]["loc"][0] == field


def test_the_view_carries_the_record_and_whose_it_is_and_no_key():
    profile = _profile(cpu=0.5, visibility="shared", shared_with=["bob"])

    view = ProfileView.model_validate(profile, from_attributes=True)

    assert view.model_dump() == profile.model_dump(exclude={"runs_as", "runs_as_fingerprint"})
