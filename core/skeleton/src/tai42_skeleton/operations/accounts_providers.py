"""The live accounts providers the operations ask, in the one order every aggregate and every choice reads."""

from __future__ import annotations

from tai42_contract.accounts import AccountsProvider, LoginAttachingProvider


def active_accounts_providers() -> list[tuple[str, AccountsProvider]]:
    """The CURRENT epoch's live accounts providers as name-sorted ``(name, provider)`` pairs.

    The registry name is the platform routing key a provider is addressed by. Filters the app's
    recorded identity providers to the accounts ones (an accounts provider IS an identity
    provider), which a request resolves on the live generation.
    """
    from tai42_skeleton.app.instance import app

    recorded = app.recorded_auth_providers()
    return [(name, provider) for name, provider in sorted(recorded.items()) if isinstance(provider, AccountsProvider)]


def active_login_attaching_provider() -> LoginAttachingProvider | None:
    """The provider the setup door attaches the owner's login through, or ``None`` where it can attach none.

    The first live one, in :func:`active_accounts_providers`' order, that can attach an interactive
    login and offers a login method; one that is off offers none.
    """
    return next(
        (
            provider
            for _name, provider in active_accounts_providers()
            if isinstance(provider, LoginAttachingProvider) and provider.login_methods()
        ),
        None,
    )


__all__ = ["active_accounts_providers", "active_login_attaching_provider"]
