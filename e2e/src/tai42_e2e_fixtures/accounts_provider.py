"""Two neutral accounts providers — neither shipped implementation — whose members are fixed by the env.

``E2E_NEUTRAL_MEMBERS`` and ``E2E_NEUTRAL_RIVAL_MEMBERS`` each map a member id to the principal
ids that member holds, as JSON (``{"m-two": ["p-a", "p-b"], "m-one": ["p-c"]}``). The providers
own those people and nothing else: they log no one in and declare no member action. A manifest
activates them by naming this module in ``lifecycle_modules`` and adding ``neutral-accounts`` and
``neutral-accounts-rival`` to ``ACCESS_CONTROL_AUTH_PROVIDERS``; the module-level registration
fires at import.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime

from pydantic import BaseModel
from tai42_contract.access_control.identity import AuthIdentity
from tai42_contract.accounts import (
    AccountsProvider,
    AccountsProviderSettings,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
)
from tai42_contract.accounts.models import SessionRevocation
from tai42_kit.accounts.registry import register_accounts_provider

PROVIDER_NAME = "neutral-accounts"
RIVAL_PROVIDER_NAME = "neutral-accounts-rival"
MEMBERS_ENV = "E2E_NEUTRAL_MEMBERS"
RIVAL_MEMBERS_ENV = "E2E_NEUTRAL_RIVAL_MEMBERS"

# One instant every member was created at, so a listing reads the same on every worker.
_CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _members_from(env: str) -> list[MemberEntry]:
    raw = os.environ.get(env)
    if not raw:
        raise RuntimeError(f"the neutral accounts provider needs {env} set")
    return [
        MemberEntry(id=member_id, email=f"{member_id}@e2e.test", created_at=_CREATED_AT, principal_ids=principals)
        for member_id, principals in json.loads(raw).items()
    ]


class _NeutralAccounts(AccountsProvider):
    """Owns the members its env names; answers ``member_of`` from them."""

    members_env: str = MEMBERS_ENV

    def __init__(self, settings: AccountsProviderSettings) -> None:
        # The injected admin services are not needed: this provider removes no one.
        del settings
        self._members = _members_from(self.members_env)

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    def display_name(self) -> str:
        return "Neutral accounts"

    async def list_members(self) -> MemberListing:
        return MemberListing(members=self._members, invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return next((member for member in self._members if principal_id in member.principal_ids), None)

    def member_actions(self) -> list[MemberAction]:
        return []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(f"the neutral accounts provider declares no member action {action_id!r}")

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None


class NeutralAccounts(_NeutralAccounts):
    """The neutral provider whose members ``E2E_NEUTRAL_MEMBERS`` names."""


class RivalNeutralAccounts(_NeutralAccounts):
    """A second neutral provider, whose members ``E2E_NEUTRAL_RIVAL_MEMBERS`` names."""

    members_env = RIVAL_MEMBERS_ENV


register_accounts_provider(PROVIDER_NAME, NeutralAccounts)
register_accounts_provider(RIVAL_PROVIDER_NAME, RivalNeutralAccounts)
