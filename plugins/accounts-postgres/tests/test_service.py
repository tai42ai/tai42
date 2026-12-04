"""Shared plumbing: the settings holder, session and invite minting, the password rule, and helpers."""

from __future__ import annotations

import pytest
from tai42_kit.accounts.sessions import session_token_hash

from tai42_accounts_postgres import service

from .conftest import FakeProviderSettings, record_provider_settings

# -- settings holder ------------------------------------------------------------


def test_provider_settings_raises_before_populated():
    # The autouse reset clears the active provider, so no provider is active this epoch.
    with pytest.raises(RuntimeError, match="no active provider"):
        service.provider_settings()


def test_provider_settings_returns_after_populated():
    settings = FakeProviderSettings(redis=object(), admin=object())
    record_provider_settings(settings)
    assert service.provider_settings() is settings


# -- minting / helpers ----------------------------------------------------------


def test_invite_prefix_and_paths():
    assert service.new_invite_token().startswith("tai-inv-")
    assert service.normalize_email("  A@B.C  ") == "a@b.c"
    assert service.invite_login_path("tok") == "/login?invite=tok"


def test_invite_login_path_follows_the_declared_hosted_ui(hosted_ui):
    hosted_ui(login_path="/signin", invite_query_key="join")
    assert service.invite_login_path("tok") == "/signin?join=tok"


def test_too_many_attempts_message_pluralizes():
    assert service.too_many_attempts_message(30) == "Too many attempts — try again in 1 minute"
    assert service.too_many_attempts_message(120) == "Too many attempts — try again in 2 minutes"


async def test_mint_session_writes_and_returns_raw(monkeypatch, sessions_store):
    monkeypatch.setattr(service, "sessions_store", lambda: sessions_store)
    raw = await service.mint_session("usr-1")
    assert raw.startswith("tai-sess-")
    assert session_token_hash(raw) in sessions_store.rows


async def test_mint_invite_writes_and_returns_raw(monkeypatch, invites_store):
    monkeypatch.setattr(service, "invites_store", lambda: invites_store)
    raw = await service.mint_invite("usr-1")
    assert raw.startswith("tai-inv-")
    row = invites_store.rows[service.invite_token_hash(raw)]
    assert row["user_id"] == "usr-1"
    assert row["consumed_at"] is None


def test_password_too_short_names_the_minimum():
    assert service.password_too_short("x" * (service.PASSWORD_MIN_LENGTH - 1)) == (
        f"Password must be at least {service.PASSWORD_MIN_LENGTH} characters"
    )
    assert service.password_too_short("x" * service.PASSWORD_MIN_LENGTH) is None
