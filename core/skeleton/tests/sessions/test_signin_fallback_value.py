"""A kind's sign-in fall-back value read as a credential of its connector: ``{way, fields}``, and its five refusals."""

from __future__ import annotations

import pytest
from tai42_contract.connectors.providers import ConnectorDescriptor

from tai42_skeleton.connectors.service.connection_service.validation import (
    MissingWayFieldError,
    UnknownWayFieldError,
    WayFieldError,
)
from tai42_skeleton.sessions.signin_fallback import SigninFallbackValue, signin_fallback_value

_SETTING = "NEUTRAL_FALLBACK"

_CONNECTOR = ConnectorDescriptor.model_validate(
    {
        "id": "neutral_signin",
        "ways": [
            {
                "id": "key",
                "label": "Key",
                "credential": {
                    "kind": "form",
                    "fields": [
                        {"key": "token", "label": "Token", "target": "env", "secret": True},
                        {"key": "region", "label": "Region", "target": "env", "required": False},
                    ],
                },
            },
            {
                "id": "pair",
                "label": "Pair",
                "credential": {
                    "kind": "form",
                    "fields": [{"key": "pair_key", "label": "Pair key", "target": "env"}],
                },
            },
            {"id": "bare", "label": "Bare", "credential": {"kind": "form"}},
            {
                "id": "signin",
                "label": "Sign in",
                "credential": {
                    "kind": "oauth",
                    "oauth": {
                        "endpoints": {"authorize": "https://idp.example/a", "token": "https://idp.example/t"},
                        "issuer": "https://idp.example",
                    },
                },
            },
        ],
    }
)


def test_a_form_way_s_fields_are_the_credential() -> None:
    value = signin_fallback_value(_SETTING, _CONNECTOR, '{"way": "key", "fields": {"token": "t-1"}}')
    assert value == SigninFallbackValue(way="key", fields={"token": "t-1"})


def test_the_fields_never_show_in_the_value_s_repr() -> None:
    value = signin_fallback_value(_SETTING, _CONNECTOR, '{"way": "key", "fields": {"token": "t-secret"}}')
    assert "t-secret" not in repr(value)


@pytest.mark.parametrize(
    ("raw", "refusal"),
    [
        ("t-1", f"{_SETTING} must be an object {{way, fields}}"),
        ('"t-1"', f"{_SETTING} must be an object {{way, fields}}"),
        ('{"way": "key"}', f"{_SETTING} must be an object {{way, fields}}"),
        ('{"way": "key", "fields": {"token": 5}}', f"{_SETTING} must be an object {{way, fields}}"),
        ('{"way": "key", "fields": {}, "more": 1}', f"{_SETTING} must be an object {{way, fields}}"),
        ('{"way": "other", "fields": {}}', f"{_SETTING}: no way other; the ways are key, pair, bare, signin"),
        ('{"way": "signin", "fields": {}}', f"{_SETTING}: way signin holds nothing the deployment can set"),
        ('{"way": "bare", "fields": {}}', f"{_SETTING}: way bare holds nothing the deployment can set"),
    ],
)
def test_a_value_that_is_no_credential_of_the_connector_is_refused_with_its_text(raw: str, refusal: str) -> None:
    with pytest.raises(ValueError, match=_SETTING) as refused:
        signin_fallback_value(_SETTING, _CONNECTOR, raw)
    assert str(refused.value) == refusal


def test_a_way_that_names_a_setting_holds_a_credential_only_while_the_deployment_sets_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ways = [way.model_copy(update={"setting": "NEUTRAL_KEYS"}) if way.id == "key" else way for way in _CONNECTOR.ways]
    connector = _CONNECTOR.model_copy(update={"ways": ways})
    raw = '{"way": "key", "fields": {"token": "t-1"}}'
    monkeypatch.delenv("NEUTRAL_KEYS", raising=False)
    with pytest.raises(ValueError, match=_SETTING) as refused:
        signin_fallback_value(_SETTING, connector, raw)
    assert str(refused.value) == f"{_SETTING}: no way key; the ways are pair, bare, signin"
    monkeypatch.setenv("NEUTRAL_KEYS", "on")
    assert signin_fallback_value(_SETTING, connector, raw).way == "key"


@pytest.mark.parametrize(
    ("raw", "refusal", "cause"),
    [
        ('{"way": "key", "fields": {"region": "eu"}}', f"{_SETTING}: way key requires token", MissingWayFieldError),
        ('{"way": "key", "fields": {"token": ""}}', f"{_SETTING}: way key requires token", MissingWayFieldError),
        (
            '{"way": "key", "fields": {"token": "t", "pair_key": "p"}}',
            f"{_SETTING}: pair_key is not a field of way key",
            UnknownWayFieldError,
        ),
    ],
)
def test_the_fields_are_checked_as_a_connection_s_and_refused_naming_the_setting(
    raw: str, refusal: str, cause: type[WayFieldError]
) -> None:
    with pytest.raises(ValueError, match=_SETTING) as refused:
        signin_fallback_value(_SETTING, _CONNECTOR, raw)
    assert str(refused.value) == refusal
    assert type(refused.value.__cause__) is cause
