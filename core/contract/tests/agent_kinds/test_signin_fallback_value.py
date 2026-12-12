"""A kind's sign-in fall-back value read as a credential of its connector: ``{way, fields}``, and its five refusals."""

from __future__ import annotations

import pytest

from tai42_contract.agent_kinds import SigninFallbackValue, signin_fallback_value
from tai42_contract.connectors.providers import ConnectorDescriptor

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
                        {"key": "token", "label": "Token", "target": "header", "secret": True},
                        {"key": "region", "label": "Region", "target": "header", "required": False},
                    ],
                },
            },
            {
                "id": "pair",
                "label": "Pair",
                "credential": {
                    "kind": "form",
                    "fields": [{"key": "pair_key", "label": "Pair key", "target": "header"}],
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
        ('{"way": "key", "fields": {"region": "eu"}}', f"{_SETTING}: way key requires token"),
        ('{"way": "key", "fields": {"token": ""}}', f"{_SETTING}: way key requires token"),
        (
            '{"way": "key", "fields": {"token": "t", "pair_key": "p"}}',
            f"{_SETTING}: pair_key is not a field of way key",
        ),
    ],
)
def test_a_value_that_is_no_credential_of_the_connector_is_refused_with_its_text(raw: str, refusal: str) -> None:
    with pytest.raises(ValueError, match=_SETTING) as refused:
        signin_fallback_value(_SETTING, _CONNECTOR, raw)
    assert str(refused.value) == refusal
