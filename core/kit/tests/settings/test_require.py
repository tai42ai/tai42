"""The shared named-error helpers: the fixed message shape, the value/secret
guards, and the fail-closed treatment of an empty secret."""

import pytest
from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import (
    NotConfiguredError,
    TaiBaseSettings,
    not_configured_message,
    require,
    require_secret,
    unset_required_settings,
)


def test_message_without_default_names_only_the_specific_var():
    assert not_configured_message("the widget", "WIDGET_URL") == "the widget is not configured: set WIDGET_URL."


def test_message_with_default_names_the_shared_alternative():
    message = not_configured_message("the widget", "WIDGET_REDIS_URL", "TAI_DEFAULT_REDIS_URL")
    assert message == "the widget is not configured: set WIDGET_REDIS_URL (or TAI_DEFAULT_REDIS_URL)."


def test_require_returns_a_configured_value():
    assert require("here", "the widget", "WIDGET_URL") == "here"


def test_require_raises_the_named_error_on_none():
    with pytest.raises(
        NotConfiguredError, match=r"the widget is not configured: set WIDGET_URL \(or TAI_DEFAULT_URL\)\."
    ):
        require(None, "the widget", "WIDGET_URL", "TAI_DEFAULT_URL")


def test_require_secret_returns_the_plaintext():
    assert require_secret(SecretStr("s3cr3t"), "the widget", "WIDGET_TOKEN") == "s3cr3t"


def test_require_secret_raises_on_unset():
    with pytest.raises(NotConfiguredError, match=r"the widget is not configured: set WIDGET_TOKEN\."):
        require_secret(None, "the widget", "WIDGET_TOKEN")


def test_require_secret_fails_closed_on_empty():
    # An empty secret must not satisfy the gate — fail CLOSED, naming the var.
    with pytest.raises(NotConfiguredError, match="WIDGET_TOKEN is set but empty"):
        require_secret(SecretStr(""), "the widget", "WIDGET_TOKEN")


class _WidgetSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="WIDGET_")

    url: str
    token: str = Field(validation_alias="GADGET_TOKEN")
    retries: int = 1


@pytest.mark.parametrize(
    ("env", "unset"),
    [
        ({}, ("WIDGET_URL", "GADGET_TOKEN")),
        ({"WIDGET_URL": "here"}, ("GADGET_TOKEN",)),
        ({"WIDGET_URL": "here", "GADGET_TOKEN": ""}, ("GADGET_TOKEN",)),
        ({"WIDGET_URL": "here", "GADGET_TOKEN": "t"}, ()),
    ],
)
def test_the_unset_required_settings_are_named_in_the_group_s_order(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], unset: tuple[str, ...]
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert unset_required_settings(_WidgetSettings) == unset


@pytest.mark.parametrize("env", [{"WIDGET_URL": "here"}, {"WIDGET_URL": "here", "GADGET_TOKEN": "t"}])
def test_a_refused_value_is_never_told_as_unset(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]):
    for name, value in {**env, "WIDGET_RETRIES": "many"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match="retries"):
        unset_required_settings(_WidgetSettings)
