"""The test's identity provider: the default name every test starts on, making one provider the only one,
and keeping one registered through a boot."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_contract.access_control.identity import IdentityProvider
from tai42_kit.access_control import registry

DEFAULT_IDENTITY_PROVIDER = "redis"


def install_sole_identity_provider(provider: IdentityProvider, name: str = DEFAULT_IDENTITY_PROVIDER) -> None:
    """Make ``provider`` the test's one identity provider, under ``name``. The registry is
    cleared first: a held name refuses a different factory, and every test starts with
    ``DEFAULT_IDENTITY_PROVIDER`` held."""
    registry.reset_registry()
    registry.register_identity_provider(name, lambda _settings: provider)


def keep_identity_provider_registered(
    monkeypatch: pytest.MonkeyPatch, name: str, factory: Callable[..., IdentityProvider]
) -> None:
    """Register ``factory`` under ``name`` now, as the registry registers it, and again after
    every identity-registry reset a boot runs. The reset itself still runs, so a manifest
    re-import's duplicate guard holds."""
    import tai42_skeleton.app.lifecycle as lifecycle

    reset = lifecycle.reset_identity_registry

    def _reset_then_register() -> None:
        reset()
        registry.register_identity_provider(name, factory)

    monkeypatch.setattr(lifecycle, "reset_identity_registry", _reset_then_register)
    registry.register_identity_provider(name, factory)
