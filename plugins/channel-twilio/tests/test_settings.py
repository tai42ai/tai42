"""Settings: env round-trips, no account value among them, and the fail-closed require helper."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.settings import reset_all_settings

from tai42_channel_twilio.settings import (
    TwilioRedisSettings,
    TwilioSettings,
    require_delivery_setting,
    twilio_redis_settings,
    twilio_settings,
)

from .conftest import DEFAULT_CONNECTION_ID


def test_env_round_trip(twilio_env):
    settings = TwilioSettings()
    assert settings.default_connection == DEFAULT_CONNECTION_ID
    assert settings.default_recipient == "+15550000002"
    assert settings.allowed_recipients == ["+15550000003", "whatsapp:+15550000004"]


def test_no_setting_holds_an_account_value():
    assert set(TwilioSettings.model_fields) == {
        "default_connection",
        "allowed_recipients",
        "default_recipient",
        "api_base_url",
        "http_timeout_seconds",
        "dedupe_ttl",
    }


def test_no_env_constructs_cleanly_all_none(no_twilio_env):
    # A library import never demands configuration: every target
    # field defaults None.
    settings = TwilioSettings()
    assert settings.default_connection is None
    assert settings.allowed_recipients == []
    assert settings.default_recipient is None


def test_allowed_recipients_comma_string_splits_strips_and_drops_empties(no_twilio_env, monkeypatch):
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", " +15550000003 ,, whatsapp:+15550000004 , ")
    reset_all_settings()
    assert TwilioSettings().allowed_recipients == ["+15550000003", "whatsapp:+15550000004"]


def test_allowed_recipients_json_list_env(no_twilio_env, monkeypatch):
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", '["+15550000003", "whatsapp:+15550000004"]')
    reset_all_settings()
    assert TwilioSettings().allowed_recipients == ["+15550000003", "whatsapp:+15550000004"]


def test_allowed_recipients_json_list_strips_and_drops_empties(no_twilio_env, monkeypatch):
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", '[" +15550000003 ", "", " whatsapp:+15550000004 "]')
    reset_all_settings()
    assert TwilioSettings().allowed_recipients == ["+15550000003", "whatsapp:+15550000004"]


def test_allowed_recipients_malformed_json_raises(no_twilio_env, monkeypatch):
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", "[not json")
    reset_all_settings()
    with pytest.raises(ValidationError, match="allowed_recipients"):
        TwilioSettings()


def test_allowed_recipients_json_non_string_items_raise(no_twilio_env, monkeypatch):
    monkeypatch.setenv("CHANNEL_TWILIO_ALLOWED_RECIPIENTS", '[["nested"]]')
    reset_all_settings()
    with pytest.raises(ValidationError, match="allowed_recipients"):
        TwilioSettings()


def test_allowed_recipients_list_passes_through(no_twilio_env):
    settings = TwilioSettings(allowed_recipients=["+15550000003"])
    assert settings.allowed_recipients == ["+15550000003"]


def test_allowed_recipients_other_type_raises(no_twilio_env):
    with pytest.raises(ValidationError, match="comma-separated string or a list"):
        TwilioSettings(allowed_recipients=123)  # type: ignore[arg-type]


def test_require_delivery_setting_raises_delivery_error_naming_env_var():
    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_DEFAULT_RECIPIENT"):
        require_delivery_setting(None, "CHANNEL_TWILIO_DEFAULT_RECIPIENT")


def test_require_delivery_setting_empty_raises_delivery_error():
    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_TWILIO_DEFAULT_CONNECTION"):
        require_delivery_setting("", "CHANNEL_TWILIO_DEFAULT_CONNECTION")


def test_require_delivery_setting_passes_value_through():
    assert require_delivery_setting("+15550000002", "CHANNEL_TWILIO_DEFAULT_RECIPIENT") == "+15550000002"


def test_api_base_url_default_and_override(no_twilio_env, monkeypatch: pytest.MonkeyPatch):
    # Production default is Twilio's REST API origin; an operator (or the e2e
    # harness pointing at a stub) may override it.
    assert TwilioSettings().api_base_url == "https://api.twilio.com/2010-04-01"
    monkeypatch.setenv("CHANNEL_TWILIO_API_BASE_URL", "http://127.0.0.1:9098")
    reset_all_settings()
    assert TwilioSettings().api_base_url == "http://127.0.0.1:9098"


def test_http_timeout_default_and_override(no_twilio_env, monkeypatch: pytest.MonkeyPatch):
    assert TwilioSettings().http_timeout_seconds == 30
    monkeypatch.setenv("CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS", "7.5")
    reset_all_settings()
    assert TwilioSettings().http_timeout_seconds == 7.5


def test_http_timeout_rejects_non_positive(no_twilio_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TWILIO_HTTP_TIMEOUT_SECONDS", "0")
    reset_all_settings()
    with pytest.raises(ValidationError, match="http_timeout_seconds"):
        TwilioSettings()


def test_dedupe_ttl_rejects_non_positive(no_twilio_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TWILIO_DEDUPE_TTL", "0")
    reset_all_settings()
    with pytest.raises(ValidationError, match="dedupe_ttl"):
        TwilioSettings()


def test_redis_settings_read_url_and_client_kwargs(twilio_env):
    settings = TwilioRedisSettings()
    assert settings.redis_url == "redis://test/0"
    assert settings.client_kwargs()["url"] == "redis://test/0"
    # decode_responses default True: the correlation getters return str.
    assert settings.client_kwargs()["decode_responses"] is True


def test_cached_accessors_reset_with_settings_cache(twilio_env, monkeypatch: pytest.MonkeyPatch):
    assert twilio_settings() is twilio_settings()
    assert twilio_redis_settings() is twilio_redis_settings()
    before = twilio_settings()
    monkeypatch.setenv("CHANNEL_TWILIO_DEFAULT_RECIPIENT", "+15559999999")
    reset_all_settings()
    after = twilio_settings()
    assert after is not before
    assert after.default_recipient == "+15559999999"
