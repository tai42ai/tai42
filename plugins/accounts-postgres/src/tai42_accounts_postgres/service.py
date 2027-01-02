"""Shared plumbing for the provider and both route modules.

The stores, minting sessions and invites, the password-length rule and email normalization.
Session tokens carry the kit's shared session-token identity (:mod:`tai42_kit.accounts.sessions`);
invite tokens carry their own prefix. Both are stored only as SHA-256.
"""

from __future__ import annotations

import logging
import math
import secrets
from datetime import UTC, datetime, timedelta

from tai42_kit.accounts.sessions import new_session_token, session_token_hash
from tai42_kit.db import component_store_settings
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_accounts_postgres.db import COMPONENT
from tai42_accounts_postgres.settings import accounts_settings
from tai42_accounts_postgres.stores import InvitesStore, SessionsStore, UsersStore, new_user_id

__all__ = ["new_user_id"]

logger = logging.getLogger(__name__)

INVITE_TOKEN_PREFIX = "tai-inv-"  # noqa: S105 - what every invite token starts with, no token

# Minimum password length (no composition rules — NIST 800-63B stance).
PASSWORD_MIN_LENGTH = 10


# -- store accessors (tests swap these for in-memory fakes) ---------------------


def users_store() -> UsersStore:
    return UsersStore(component_store_settings(COMPONENT))


def sessions_store() -> SessionsStore:
    return SessionsStore(component_store_settings(COMPONENT))


def invites_store() -> InvitesStore:
    return InvitesStore(component_store_settings(COMPONENT))


# -- minting / normalization ----------------------------------------------------


def normalize_email(email: str) -> str:
    """The stored form: trimmed and lowercased (uniqueness is on this value)."""
    return email.strip().lower()


def new_account_email(email: str) -> str:
    """The stored form of a new account's ``email``; one that is blank raises ``ValueError``."""
    stored = normalize_email(email)
    if not stored:
        raise ValueError("email is blank")
    return stored


def password_too_short(password: str) -> str | None:
    """The refusal message when ``password`` is under :data:`PASSWORD_MIN_LENGTH`, else ``None``."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
    return None


def new_invite_token() -> str:
    return f"{INVITE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def invite_token_hash(token: str) -> str:
    """The at-rest form of an invite token: its SHA-256 digest, the same primitive API keys use."""
    return hash_api_key(token)


async def mint_session(user_id: str) -> str:
    """Create a session for ``user_id`` and return the RAW token (shown once)."""
    settings = accounts_settings()
    raw = new_session_token()
    absolute_expires_at = datetime.now(UTC) + timedelta(seconds=settings.session_absolute_seconds)
    await sessions_store().create(session_token_hash(raw), user_id, absolute_expires_at)
    return raw


async def mint_invite(user_id: str) -> str:
    """Create a one-time invite for ``user_id`` and return the RAW token (shown once)."""
    raw = new_invite_token()
    expires_at = datetime.now(UTC) + timedelta(seconds=accounts_settings().invite_ttl_seconds)
    await invites_store().create(invite_token_hash(raw), user_id, expires_at)
    return raw


def invite_login_path(raw_invite_token: str) -> str:
    """The origin-relative hosted-UI path an admin hands to the invitee: the declared login page and invite key."""
    from tai42_contract.app import tai42_app

    paths = tai42_app.http.hosted_ui()
    return f"{paths.login_path}?{paths.invite_query_key}={raw_invite_token}"


def too_many_attempts_message(retry_after: int) -> str:
    """The informative 429 body text, surfaced verbatim in the throttled response."""
    minutes = max(1, math.ceil(retry_after / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return f"Too many attempts — try again in {minutes} {unit}"
