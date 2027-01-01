"""The session-token identity every accounts provider shares.

A session token is an opaque string: ``SESSION_TOKEN_PREFIX`` followed by 32 random
url-safe bytes. The prefix sets session tokens apart from ``sk-`` API keys, so a provider
answers "is this token ours?" without a store read. A token is stored only as its SHA-256
digest — the same primitive API keys use. The session lifecycle (storage, expiry, records)
stays with each provider.
"""

from __future__ import annotations

import secrets

from tai42_kit.utils.data.string_util import hash_api_key

SESSION_TOKEN_PREFIX = "tai-sess-"  # noqa: S105 - the public prefix every session token opens with, no token


def new_session_token() -> str:
    """A fresh raw session token, shown to its holder once and never stored."""
    return f"{SESSION_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def is_session_token(token: str) -> bool:
    """Whether ``token`` has the session-token shape, so a non-session credential is rejected without a store read."""
    return token.startswith(SESSION_TOKEN_PREFIX)


def session_token_hash(token: str) -> str:
    """The at-rest form of a session token: its hex SHA-256 digest."""
    return hash_api_key(token)


__all__ = [
    "SESSION_TOKEN_PREFIX",
    "is_session_token",
    "new_session_token",
    "session_token_hash",
]
