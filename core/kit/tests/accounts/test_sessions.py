"""The session-token identity every accounts provider shares: the prefix, the mint, the "is ours" test and
the at-rest hash."""

from __future__ import annotations

import hashlib

from tai42_kit.accounts.sessions import (
    SESSION_TOKEN_PREFIX,
    is_session_token,
    new_session_token,
    session_token_hash,
)


def test_new_session_token_carries_the_prefix_and_is_unique() -> None:
    first, second = new_session_token(), new_session_token()
    assert first.startswith(SESSION_TOKEN_PREFIX)
    assert second.startswith(SESSION_TOKEN_PREFIX)
    assert first != second
    # token_urlsafe(32) encodes 32 random bytes as 43 url-safe characters.
    assert len(first) == len(SESSION_TOKEN_PREFIX) + 43


def test_is_session_token_accepts_a_minted_token_and_rejects_others() -> None:
    assert is_session_token(new_session_token())
    assert not is_session_token("sk-an-api-key")
    assert not is_session_token("")


def test_session_token_hash_is_the_sha256_hex_digest() -> None:
    token = new_session_token()
    assert session_token_hash(token) == hashlib.sha256(token.encode()).hexdigest()
    assert session_token_hash(token) != token
