"""Env mapping, secret masking, and the loud require helpers."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.settings import (
    TelegramSettings,
    telegram_correlation_settings,
    telegram_settings,
)

from .conftest import CONNECTION_ID


def test_env_mapping():
    settings = telegram_settings()
    assert settings.default_connection == CONNECTION_ID
    assert settings.default_recipient == "777"
    assert settings.allowed_recipients == ["888", "999"]
    assert settings.webhook_secret is not None
    assert settings.webhook_secret.get_secret_value() == "s3cret_token"
    assert settings.api_base_url == "https://api.telegram.org"
    assert settings.http_timeout_seconds == 30
    assert settings.dedupe_ttl == 172_800


def test_manager_bot_and_default_connection_are_unset_by_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CHANNEL_TELEGRAM_DEFAULT_CONNECTION")
    reset_all_settings()
    assert telegram_settings().manager_bot_token is None
    assert telegram_settings().default_connection is None


def test_allowed_recipients_comma_string_split_strip_drop_empty(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", " -1001234567890 ,@ops_bot, ,888,")
    reset_all_settings()
    assert telegram_settings().allowed_recipients == ["-1001234567890", "@ops_bot", "888"]


def test_allowed_recipients_unset_defaults_empty(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS")
    reset_all_settings()
    assert telegram_settings().allowed_recipients == []


def test_allowed_recipients_json_list_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", '["888","999"]')
    reset_all_settings()
    assert telegram_settings().allowed_recipients == ["888", "999"]


def test_allowed_recipients_json_string_direct():
    settings = TelegramSettings(allowed_recipients='["-1001234567890", "@ops_bot"]')  # pyright: ignore[reportArgumentType]
    assert settings.allowed_recipients == ["-1001234567890", "@ops_bot"]


def test_allowed_recipients_json_items_stripped_empties_dropped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", ' [" 888 ", "@ops_bot", "", "  "] ')
    reset_all_settings()
    assert telegram_settings().allowed_recipients == ["888", "@ops_bot"]


def test_allowed_recipients_malformed_json_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", '["888", "999"')
    reset_all_settings()
    with pytest.raises(ValidationError, match="allowed_recipients"):
        TelegramSettings()


def test_allowed_recipients_json_non_string_entry_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS", '["888", 999]')
    reset_all_settings()
    with pytest.raises(ValidationError, match="entries must be strings"):
        TelegramSettings()


def test_allowed_recipients_list_normalized():
    settings = TelegramSettings(allowed_recipients=[" 777 ", "@ops_bot", ""])
    assert settings.allowed_recipients == ["777", "@ops_bot"]


def test_allowed_recipients_other_shape_raises():
    with pytest.raises(ValidationError, match="comma-separated string or a list"):
        TelegramSettings(allowed_recipients=777)  # pyright: ignore[reportArgumentType]


def test_secrets_masked_in_repr_and_str(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN", "999:manager-token")
    reset_all_settings()
    settings = telegram_settings()
    for rendered in (repr(settings), str(settings)):
        assert "999:manager-token" not in rendered
        assert "s3cret_token" not in rendered


def test_correlation_settings_client_kwargs():
    kwargs = telegram_correlation_settings().client_kwargs()
    assert kwargs["url"] == "redis://localhost:6379/0"
    assert kwargs["decode_responses"] is True


def test_zero_timeout_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_HTTP_TIMEOUT_SECONDS", "0")
    reset_all_settings()
    with pytest.raises(ValidationError, match="http_timeout_seconds"):
        TelegramSettings()


def test_dedupe_ttl_rejects_non_positive(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_DEDUPE_TTL", "0")
    reset_all_settings()
    with pytest.raises(ValidationError, match="dedupe_ttl"):
        TelegramSettings()


def test_the_tap_time_alone_is_marked_as_a_connections_own():
    marks = {name: field.json_schema_extra for name, field in TelegramSettings.model_fields.items()}
    assert {name: mark for name, mark in marks.items() if mark} == {
        "option_tap_ttl_seconds": {"own_of": "channel connection"}
    }
