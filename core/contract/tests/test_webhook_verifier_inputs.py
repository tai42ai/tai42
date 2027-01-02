"""What a webhook verifier reads: a header under any case, and its binding's secret and numbers, failing closed."""

from __future__ import annotations

import pytest

from tai42_contract.webhooks import header_value, positive_int_from_config, secret_from_config

_VARIABLE = "EXAMPLE_WEBHOOK_SECRET"
_CONFIG = {"secret_env": _VARIABLE}


@pytest.mark.parametrize("sent", ["X-Signature", "x-signature", "X-SIGNATURE"])
def test_a_header_is_found_under_any_case(sent: str):
    assert header_value({"Other": "1", sent: "abc"}, "X-Signature") == "abc"


def test_a_missing_header_is_none():
    assert header_value({"Other": "1"}, "X-Signature") is None


def test_the_secret_is_the_named_variable_s_bytes(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(_VARIABLE, "clé")
    assert secret_from_config(_CONFIG) == "clé".encode()


def test_a_missing_key_and_a_missing_variable_raise(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(_VARIABLE, raising=False)
    with pytest.raises(KeyError, match="secret_env"):
        secret_from_config({})
    with pytest.raises(KeyError, match=_VARIABLE):
        secret_from_config(_CONFIG)


def test_an_empty_variable_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(_VARIABLE, "")
    with pytest.raises(ValueError, match=f"'{_VARIABLE}' is set but empty"):
        secret_from_config(_CONFIG)


def test_a_configured_number_is_read_and_an_absent_one_is_the_default():
    assert positive_int_from_config({"window": 5}, "window", 60) == 5
    assert positive_int_from_config({}, "window", 60) == 60


@pytest.mark.parametrize("value", [None, True, "5", 1.5])
def test_a_configured_value_that_is_no_int_raises(value: object):
    with pytest.raises(ValueError, match="window must be an int, got"):
        positive_int_from_config({"window": value}, "window", 60)


@pytest.mark.parametrize("value", [0, -1])
def test_a_configured_number_that_is_not_positive_raises(value: int):
    with pytest.raises(ValueError, match=f"window must be positive, got {value}"):
        positive_int_from_config({"window": value}, "window", 60)
