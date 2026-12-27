"""Neutral fixtures for the MCP door: an identity provider that declares an authorization server.

``DeclaringTokenProvider`` declares one authorization server and accepts one static token —
deliberately not a token validator of any standard kind — and records the request resource
it saw on every validation, so a test proves both seams the door adds to the identity
contract: the declaration and the request resource.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from tai42_contract.access_control.context import get_request_resource
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider
from tai42_kit.access_control import registry
from tai42_kit.settings import reset_all_settings

from .._deployment_settings import set_public_base_url
from .._identity_provider import keep_identity_provider_registered

ISSUER = "https://issuer.example/realm"
STATIC_TOKEN = "door-static-token"
STATIC_USER = "door-user"
PUBLIC_BASE_URL = "https://public.example"
PROVIDER_NAME = "door-fixture"


class DeclaringTokenProvider(IdentityProvider):
    """Declares ``ISSUER`` and accepts ``STATIC_TOKEN`` as ``STATIC_USER``; records each request resource it reads."""

    def __init__(self, *, accepted_resource: str | None = None) -> None:
        self.seen_resources: list[str | None] = []
        self._accepted_resource = accepted_resource

    async def validate_token(self, token: str) -> AuthIdentity | None:
        resource = get_request_resource()
        self.seen_resources.append(resource)
        if token != STATIC_TOKEN:
            return None
        if self._accepted_resource is not None and resource != self._accepted_resource:
            return None
        return AuthIdentity(user_id=STATIC_USER, claims={})

    def authorization_servers(self) -> tuple[str, ...]:
        return (ISSUER,)


def register_declaring_provider(provider: DeclaringTokenProvider) -> None:
    """Register ``provider`` (one shared instance) in the identity registry."""
    registry.register_identity_provider(PROVIDER_NAME, lambda _settings: provider)


@contextmanager
def public_base_url(monkeypatch: pytest.MonkeyPatch, value: str | None) -> Iterator[None]:
    """Set (or unset) ``TAI_PUBLIC_BASE_URL`` for the block."""
    set_public_base_url(monkeypatch, value)
    try:
        yield
    finally:
        reset_all_settings()


def fresh_serving_core(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the process app a serving core built now, so its access-control stack follows the current env.

    The adapter builds its middleware list and memoizes its provider chain once per serving
    core; a core built by an earlier test would keep that test's stack and providers. The recorded
    providers of the core it replaces are recorded on the new one, as a boot records them.
    """
    from tai42_skeleton.app.instance import app

    core = app._build_serving_core()
    core.active_auth_providers.update(app._serving_core.active_auth_providers)
    monkeypatch.setattr(app, "_scaffold_core", core)


def install_declaring_provider(monkeypatch: pytest.MonkeyPatch, provider: DeclaringTokenProvider) -> None:
    """Register ``provider`` for a full boot: re-registered after every identity-registry reset the boot runs."""
    keep_identity_provider_registered(monkeypatch, PROVIDER_NAME, lambda _settings: provider)
