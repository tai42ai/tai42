"""The one ownership check under test: a stand-in admitting every use, and the ownership rule turned on or off."""

from __future__ import annotations

from collections.abc import Collection
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import DISABLED_CLAIM, AccessPolicy

from tai42_skeleton.access_control import feature_reach
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.ownership import check


async def admit_every_use(*_args: Any, **_kwargs: Any) -> None:
    """Admit the act asked, whatever the record and the acting principal."""
    return None


async def held_by_no_record(*_args: Any) -> None:
    """A name no record in flight holds, whatever is in flight: its use is the caller's own."""
    return None


async def every_registered_preset() -> set[str]:
    """Every preset the live preset manager holds: each one usable, whatever its record."""
    from tai42_skeleton.app.instance import app

    return set(app.preset_manager.registered_names())


def set_ownership_gate(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """The ownership rule as access control ``enable`` has it: off, the deployment's own principal owns every record."""
    settings = AccessControlSettings(enable=enable)
    monkeypatch.setattr("tai42_skeleton.ownership.check.access_control_settings", lambda: settings)
    monkeypatch.setattr("tai42_skeleton.ownership.standing.access_control_settings", lambda: settings)
    monkeypatch.setattr("tai42_skeleton.storage.everyone_shared.access_control_settings", lambda: settings)
    monkeypatch.setattr("tai42_skeleton.jq_library.holder.access_control_settings", lambda: settings)


async def readable_whole(tags: Collection[str]) -> frozenset[str]:
    """Every feature tag asked, as a role that reads them all answers."""
    return frozenset(tags)


def every_role_reads_every_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ownership rule with access control on, the role of whoever acts or is asked of reading every feature."""

    async def principal_readable(_principal: str, tags: Collection[str]) -> frozenset[str]:
        return await readable_whole(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr("tai42_skeleton.ownership.check.readable_feature_tags", readable_whole)
    monkeypatch.setattr("tai42_skeleton.ownership.check.principal_readable_feature_tags", principal_readable)


def account_disabled(monkeypatch: pytest.MonkeyPatch, principal: str) -> None:
    """``principal``'s account disabled: its own role is read from that stored policy, any other's as before."""
    others = check.principal_readable_feature_tags

    async def readable(asked: str, tags: Collection[str]) -> frozenset[str]:
        reads = feature_reach.principal_readable_feature_tags if asked == principal else others
        return await reads(asked, tags)

    async def version() -> int:
        return 1

    async def policy_at(_user_id: str, _version: int) -> AccessPolicy:
        return AccessPolicy(scopes=["*"], policy_data={DISABLED_CLAIM: True})

    enforcer = SimpleNamespace(current_policy_version=version, get_policy_at=policy_at)
    monkeypatch.setattr(feature_reach, "access_control_settings", lambda: AccessControlSettings(enable=True))
    monkeypatch.setattr(feature_reach, "policy_enforcer", lambda _settings: enforcer)
    monkeypatch.setattr(check, "principal_readable_feature_tags", readable)
