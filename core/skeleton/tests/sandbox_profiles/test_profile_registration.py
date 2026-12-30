"""The sandbox profile kind's registration, and what it answers on a deployment with no database."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND

from tai42_skeleton.sandbox_profiles import store
from tai42_skeleton.sandbox_profiles.ownership import sandbox_profile_registration


def test_the_kind_goes_with_its_owner_and_is_shared_at_its_route() -> None:
    registration = sandbox_profile_registration()

    assert registration.kind is SANDBOX_PROFILE_KIND
    assert registration.share_route == "/api/sandbox/profiles/{name}/share"
    assert registration.remove_with_owner is not None
    assert (registration.told, registration.label) == (None, None)


async def test_a_deployment_with_no_database_holds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "component_store_configured", lambda _component: False)
    registration = sandbox_profile_registration()
    assert registration.remove_with_owner is not None

    assert await registration.list_by_owner("alice") == []
    assert await registration.remove_with_owner("alice", ["small"]) == ["small"]
