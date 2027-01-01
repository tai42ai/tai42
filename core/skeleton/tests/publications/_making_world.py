"""The principals, keys and limits a publication is made and saved under, access control on, with no store of theirs."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.models import AccessPolicy

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.policy_rows import ACCOUNT_ANCHOR_CLAIM
from tai42_skeleton.authz import execution
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations.limits.defaults import PersonSettingsDefaults
from tai42_skeleton.operations.limits.effective import EffectiveLimits, values_in_effect
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.publications import create
from tai42_skeleton.publications import previews

from .._deployment_settings import set_public_base_url, set_publish_domain
from .._fakes.access_control_gate import set_caller_resolution_gate, set_execution_gate
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from ._owner_names import name_the_owners


def _minted(owner: str, fingerprint: str) -> AccessPolicy:
    return AccessPolicy(scopes=["read"], policy_data={OWNER_USER_ID_CLAIM: owner, KEY_FINGERPRINT_CLAIM: fingerprint})


#: ``alice`` with her key ``alice-bot``, and ``bob`` with ``bob-bot``.
_POLICIES = {
    "alice": AccessPolicy(scopes=["read"], policy_data={ACCOUNT_ANCHOR_CLAIM: "anchor-a"}),
    "alice-bot": _minted("alice", "print-a"),
    "bob": AccessPolicy(scopes=["read"], policy_data={ACCOUNT_ANCHOR_CLAIM: "anchor-b"}),
    "bob-bot": _minted("bob", "print-b"),
}


class _Enforcer:
    def __init__(self, _settings: object) -> None:
        pass

    async def current_policy_version(self) -> int:
        return 1

    async def get_policy_at(self, user_id: str, version: int) -> AccessPolicy:
        return _POLICIES.get(user_id, AccessPolicy(scopes=[]))

    async def get_policy(self, user_id: str) -> AccessPolicy:
        return await self.get_policy_at(user_id, 1)


@dataclass
class PersonLimits:
    """Every person's limits: the deployment's but for ``override``, over the principals ``persons`` gives them."""

    override: PersonLimitsOverride = field(default_factory=PersonLimitsOverride)
    persons: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])

    async def effective(self, principal_id: str) -> EffectiveLimits:
        return EffectiveLimits(
            person=Person(key=principal_id, principal_ids=self.persons.get(principal_id, (principal_id,))),
            values=values_in_effect(self.override, PersonSettingsDefaults()),
        )


def stand_making_world(monkeypatch: pytest.MonkeyPatch) -> PersonLimits:
    """Stand the principals and their keys, publishing under ``pages.example.net``; answers the persons' limits."""

    async def account(user_id: str) -> dict[str, str] | None:
        return {"user_id": user_id, "kind": "human"} if user_id in ("alice", "bob") else None

    async def carries(*_args: object, **_kwargs: object) -> object:
        return object()

    limits = PersonLimits()
    set_public_base_url(monkeypatch, "https://tai.example.net")
    set_publish_domain(monkeypatch, "pages.example.net")
    set_execution_gate(monkeypatch, enable=True)
    set_caller_resolution_gate(monkeypatch, enable=True)
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    name_the_owners(monkeypatch)
    for module in (execution, authority):
        monkeypatch.setattr(module, "policy_enforcer", _Enforcer)
    monkeypatch.setattr(management, "get_principal", account)
    monkeypatch.setattr(authority, "assert_identity_carries_authority", carries)
    monkeypatch.setattr(authority, "assert_runs_as_evaluable", carries)
    for module in (create, previews):
        monkeypatch.setattr(module, "effective_limits", limits.effective)
    return limits
