"""An identity provider that authenticates nobody: it validates tokens only and mints no keys."""

from __future__ import annotations

from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider


class NoIdentityProvider(IdentityProvider):
    """Answers no identity for every token."""

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None
