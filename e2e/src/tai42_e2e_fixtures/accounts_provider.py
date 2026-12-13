"""The neutral accounts provider, ``neutral-accounts``, whose members ``E2E_NEUTRAL_MEMBERS`` names.

A manifest activates it by naming this module in ``lifecycle_modules`` and adding ``neutral-accounts`` to
``ACCESS_CONTROL_AUTH_PROVIDERS``; the module-level registration fires at import.
"""

from __future__ import annotations

from tai42_kit.accounts.registry import register_accounts_provider

from tai42_e2e_fixtures.env_members_accounts import EnvMembersAccounts

PROVIDER_NAME = "neutral-accounts"
MEMBERS_ENV = "E2E_NEUTRAL_MEMBERS"


class NeutralAccounts(EnvMembersAccounts):
    """The neutral provider whose members ``E2E_NEUTRAL_MEMBERS`` names."""

    members_env = MEMBERS_ENV


register_accounts_provider(PROVIDER_NAME, NeutralAccounts)
