"""Settings: env round-trips and bounded numerics (the store connection's own
fail-closed guard is exercised in ``test_store``, which owns it)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_kit.settings import reset_all_settings

from tai42_channel_web.settings import (
    WebRedisSettings,
    WebSettings,
    web_redis_settings,
    web_settings,
)
from tai42_channel_web.store.chat_settings import WebChatSettings


def test_defaults_construct_cleanly(no_web_env):
    # A library import never demands configuration: every field carries a safe default.
    settings = WebSettings()
    assert settings.transcript_max_entries == 1000
    assert settings.transcript_ttl_seconds == 30 * 86400
    assert settings.blocking_grace_seconds == 5.0
    assert settings.keepalive_seconds == 15
    # A public cookie is Secure by default; the plaintext-origin opt-out is explicit.
    assert settings.session_cookie_secure is True
    assert settings.session_ttl_seconds == settings.transcript_ttl_seconds
    assert settings.max_body_bytes == 65536
    assert settings.max_streams_per_visitor == 4
    assert settings.max_streams_total == 500
    assert settings.page_title == "Chat"
    assert settings.backlog_batch_entries == 200
    # A fresh mint is short-lived until its cookie comes back.
    assert settings.session_pending_ttl_seconds == 600
    assert settings.session_pending_ttl_seconds < settings.session_ttl_seconds
    # A refused answer may be re-answered, but never in an unbounded loop.
    assert settings.max_answer_retries == 5
    # The per-message attachment count cap; the messages door enforces the count against
    # this setting (the dtos layer bounds only each id's shape).
    assert settings.max_attachments_per_message == 10


def test_env_override(no_web_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_WEB_TRANSCRIPT_MAX_ENTRIES", "50")
    monkeypatch.setenv("CHANNEL_WEB_TRANSCRIPT_TTL_SECONDS", "3600")
    monkeypatch.setenv("CHANNEL_WEB_KEEPALIVE_SECONDS", "5")
    monkeypatch.setenv("CHANNEL_WEB_BLOCKING_GRACE_SECONDS", "2.5")
    monkeypatch.setenv("CHANNEL_WEB_SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("CHANNEL_WEB_SESSION_TTL_SECONDS", "600")
    monkeypatch.setenv("CHANNEL_WEB_MAX_BODY_BYTES", "2048")
    monkeypatch.setenv("CHANNEL_WEB_MAX_STREAMS_PER_VISITOR", "2")
    monkeypatch.setenv("CHANNEL_WEB_MAX_STREAMS_TOTAL", "7")
    monkeypatch.setenv("CHANNEL_WEB_PAGE_TITLE", "Console")
    reset_all_settings()
    settings = WebSettings()
    assert settings.max_body_bytes == 2048
    assert settings.max_streams_per_visitor == 2
    assert settings.max_streams_total == 7
    assert settings.transcript_max_entries == 50
    assert settings.transcript_ttl_seconds == 3600
    assert settings.keepalive_seconds == 5
    assert settings.blocking_grace_seconds == 2.5
    assert settings.session_cookie_secure is False
    assert settings.session_ttl_seconds == 600
    assert settings.page_title == "Console"


def test_backlog_and_answer_env_override(no_web_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_WEB_BACKLOG_BATCH_ENTRIES", "25")
    monkeypatch.setenv("CHANNEL_WEB_SESSION_PENDING_TTL_SECONDS", "90")
    monkeypatch.setenv("CHANNEL_WEB_MAX_ANSWER_RETRIES", "2")
    monkeypatch.setenv("CHANNEL_WEB_MAX_ATTACHMENTS_PER_MESSAGE", "3")
    reset_all_settings()
    settings = WebSettings()
    assert settings.backlog_batch_entries == 25
    assert settings.session_pending_ttl_seconds == 90
    assert settings.max_answer_retries == 2
    assert settings.max_attachments_per_message == 3


@pytest.mark.parametrize(
    ("env_var", "value"),
    [
        ("CHANNEL_WEB_TRANSCRIPT_MAX_ENTRIES", "0"),
        ("CHANNEL_WEB_TRANSCRIPT_TTL_SECONDS", "0"),
        ("CHANNEL_WEB_BLOCKING_GRACE_SECONDS", "0"),
        ("CHANNEL_WEB_KEEPALIVE_SECONDS", "0"),
        ("CHANNEL_WEB_SESSION_TTL_SECONDS", "0"),
        ("CHANNEL_WEB_MAX_BODY_BYTES", "0"),
        ("CHANNEL_WEB_MAX_STREAMS_PER_VISITOR", "0"),
        ("CHANNEL_WEB_MAX_STREAMS_TOTAL", "0"),
        ("CHANNEL_WEB_BACKLOG_BATCH_ENTRIES", "0"),
        ("CHANNEL_WEB_SESSION_PENDING_TTL_SECONDS", "0"),
        ("CHANNEL_WEB_MAX_ANSWER_RETRIES", "0"),
        ("CHANNEL_WEB_MAX_ATTACHMENTS_PER_MESSAGE", "0"),
    ],
)
def test_non_positive_numeric_rejected(no_web_env, monkeypatch: pytest.MonkeyPatch, env_var: str, value: str):
    monkeypatch.setenv(env_var, value)
    reset_all_settings()
    with pytest.raises(ValidationError):
        WebSettings()


def test_store_off_page_words_default_and_override(no_web_env, monkeypatch: pytest.MonkeyPatch):
    settings = WebSettings()
    assert settings.store_off_title == "Chat is unavailable"
    assert settings.store_off_text == "This chat is not switched on. Please contact the site owner."
    monkeypatch.setenv("CHANNEL_WEB_STORE_OFF_TITLE", "Closed")
    monkeypatch.setenv("CHANNEL_WEB_STORE_OFF_TEXT", "Come back later.")
    reset_all_settings()
    overridden = WebSettings()
    assert (overridden.store_off_title, overridden.store_off_text) == ("Closed", "Come back later.")


@pytest.mark.parametrize("env_var", ["CHANNEL_WEB_STORE_OFF_TITLE", "CHANNEL_WEB_STORE_OFF_TEXT"])
def test_blank_store_off_page_words_rejected(no_web_env, monkeypatch: pytest.MonkeyPatch, env_var: str):
    # An EMPTY env value reads as absent (the settings layer's ``env_ignore_empty``) and keeps
    # the default; a whitespace-only one is a set value and refused.
    monkeypatch.setenv(env_var, "   ")
    reset_all_settings()
    with pytest.raises(ValidationError, match=env_var.removeprefix("CHANNEL_WEB_").lower()):
        WebSettings()


def test_redis_settings_read_url_and_client_kwargs(web_env):
    settings = WebRedisSettings()
    assert settings.redis_url == "redis://test/0"
    assert settings.client_kwargs()["url"] == "redis://test/0"
    # decode_responses default True: the store getters return str.
    assert settings.client_kwargs()["decode_responses"] is True


def test_cached_accessors_reset_with_settings_cache(web_env, monkeypatch: pytest.MonkeyPatch):
    assert web_settings() is web_settings()
    assert web_redis_settings() is web_redis_settings()
    before = web_settings()
    monkeypatch.setenv("CHANNEL_WEB_KEEPALIVE_SECONDS", "9")
    reset_all_settings()
    after = web_settings()
    assert after is not before
    assert after.keepalive_seconds == 9


def test_the_settings_a_web_chat_may_set_its_own_of_say_so():
    marked = {
        name for name, field in WebSettings.model_fields.items() if field.json_schema_extra == {"own_of": "web chat"}
    }
    assert marked == set(WebChatSettings.model_fields) - {"media"}
