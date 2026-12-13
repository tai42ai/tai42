"""The rival neutral accounts provider, ``neutral-accounts-rival``, whose members ``E2E_NEUTRAL_RIVAL_MEMBERS`` names.

A manifest activates it by naming this module in ``lifecycle_modules`` and adding ``neutral-accounts-rival`` to
``ACCESS_CONTROL_AUTH_PROVIDERS``; the module-level registration fires at import.
"""

from __future__ import annotations

from tai42_kit.accounts.registry import register_accounts_provider

from tai42_e2e_fixtures.env_members_accounts import EnvMembersAccounts

RIVAL_PROVIDER_NAME = "neutral-accounts-rival"
RIVAL_MEMBERS_ENV = "E2E_NEUTRAL_RIVAL_MEMBERS"


class RivalNeutralAccounts(EnvMembersAccounts):
    """A second neutral provider, whose members ``E2E_NEUTRAL_RIVAL_MEMBERS`` names."""

    members_env = RIVAL_MEMBERS_ENV


register_accounts_provider(RIVAL_PROVIDER_NAME, RivalNeutralAccounts)
