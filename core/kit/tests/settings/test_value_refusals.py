"""What the registered groups refuse of the process env: one line per refusal, naming the env var and no secret."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from typing import ClassVar, Self

import pytest
from pydantic import AliasChoices, BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import DefaultNamespaceMixin, TaiBaseSettings, settings_value_refusals
from tai42_kit.settings.registry import registered_only

_NOT_AN_INTEGER = "Input should be a valid integer, unable to parse string as an integer"


class _Entry(BaseModel):
    label: str


class _StoreSettings(DefaultNamespaceMixin, TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_STORE_")
    tai_default_fields: ClassVar[Mapping[str, str]] = {"port": "neutral_port"}

    port: int = 1
    token: SecretStr | None = Field(default=None, min_length=20)


class _NeutralSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_")

    store: _StoreSettings = Field(default_factory=_StoreSettings)
    size: int = 1
    low: int = 1
    high: int = 5
    names: list[str] = Field(default_factory=list)
    entries: list[_Entry] = Field(default_factory=list)
    aliased: int = Field(default=1, validation_alias=AliasChoices("NEUTRAL_FIRST", "NEUTRAL_SECOND"))
    passphrase: str = Field(default="", json_schema_extra={"secret": True})

    @field_validator("passphrase", mode="before")
    @classmethod
    def _quote(cls, value: str) -> str:
        if value == "hunter2":
            raise ValueError(f"{value!r} is too common")
        return value

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.low > self.high:
            raise ValueError("NEUTRAL_LOW must not exceed NEUTRAL_HIGH")
        return self


class _RequiredSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_REQUIRED_")

    host: str
    port: int


class _FaultySettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_FAULTY_")

    mode: str = ""

    @field_validator("mode")
    @classmethod
    def _look_up(cls, value: str) -> str:
        return {"": ""}[value]


@pytest.fixture(autouse=True)
def _neutral_groups() -> Iterator[None]:
    with registered_only(_StoreSettings, _NeutralSettings, _RequiredSettings, _FaultySettings):
        yield


def _refused(monkeypatch: pytest.MonkeyPatch, env: Mapping[str, str]) -> list[str]:
    with monkeypatch.context() as patched:
        for name, value in env.items():
            patched.setenv(name, value)
        return sorted(refusal.text for refusal in settings_value_refusals())


@pytest.mark.parametrize(
    ("env", "lines"),
    [
        ({}, []),
        ({"NEUTRAL_SIZE": "2"}, []),
        ({"NEUTRAL_SIZE": "x"}, [f"NEUTRAL_SIZE: {_NOT_AN_INTEGER}"]),
        (
            {"NEUTRAL_SIZE": "x", "NEUTRAL_LOW": "y"},
            [f"NEUTRAL_LOW: {_NOT_AN_INTEGER}", f"NEUTRAL_SIZE: {_NOT_AN_INTEGER}"],
        ),
        ({"NEUTRAL_LOW": "9"}, ["_NeutralSettings: Value error, NEUTRAL_LOW must not exceed NEUTRAL_HIGH"]),
        ({"NEUTRAL_NAMES": "a,b"}, ["NEUTRAL_NAMES: not valid JSON"]),
        ({"NEUTRAL_ENTRIES": '[{"label": "a"}, {}]'}, ["NEUTRAL_ENTRIES: 1.label: Field required"]),
        ({"NEUTRAL_SECOND": "x"}, [f"NEUTRAL_SECOND: {_NOT_AN_INTEGER}"]),
        ({"NEUTRAL_FAULTY_MODE": "x"}, ["_FaultySettings: cannot be read (KeyError)"]),
    ],
    ids=["unset", "read", "one", "two", "together", "undecoded", "inside a value", "second name", "another fault"],
)
def test_each_refusal_is_a_line_naming_what_refuses_it(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], lines: list[str]
) -> None:
    assert _refused(monkeypatch, env) == lines


def test_a_nested_group_s_refusal_is_told_once_by_its_own_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _refused(monkeypatch, {"NEUTRAL_STORE_PORT": "x"}) == [f"NEUTRAL_STORE_PORT: {_NOT_AN_INTEGER}"]


def test_a_nested_group_s_json_name_is_named_with_the_path_inside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _refused(monkeypatch, {"NEUTRAL_STORE": '{"port": "x"}'}) == [
        "NEUTRAL_STORE: port: the value is refused (int_parsing)"
    ]


def test_a_value_of_the_default_namespace_is_named_by_its_shared_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _refused(monkeypatch, {"TAI_DEFAULT_NEUTRAL_PORT": "x"}) == [f"TAI_DEFAULT_NEUTRAL_PORT: {_NOT_AN_INTEGER}"]


def test_a_required_setting_the_env_leaves_unset_is_no_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _refused(monkeypatch, {"NEUTRAL_REQUIRED_HOST": "h"}) == []
    assert _refused(monkeypatch, {"NEUTRAL_REQUIRED_PORT": "x"}) == [f"NEUTRAL_REQUIRED_PORT: {_NOT_AN_INTEGER}"]


@pytest.mark.parametrize(
    ("env", "line"),
    [
        ({"NEUTRAL_PASSPHRASE": "hunter2"}, "NEUTRAL_PASSPHRASE: the value is refused (value_error)"),
        ({"NEUTRAL_STORE_TOKEN": "hunter2"}, "NEUTRAL_STORE_TOKEN: the value is refused (too_short)"),
        ({"NEUTRAL_STORE": '{"token": "hunter2"}'}, "NEUTRAL_STORE: token: the value is refused (too_short)"),
        ({"NEUTRAL_NAMES": "hunter2"}, "NEUTRAL_NAMES: not valid JSON"),
    ],
)
def test_a_refusal_carries_no_secret(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], line: str) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    refusals = settings_value_refusals()

    assert [refusal.text for refusal in refusals] == [line]
    assert "hunter2" not in repr(refusals)


@pytest.mark.parametrize("name", ["NEUTRAL_SIZE", "NEUTRAL_NAMES"])
def test_two_refused_values_of_one_variable_are_two_refusals(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "x")
    first = settings_value_refusals()
    again = settings_value_refusals()
    monkeypatch.setenv(name, "y")
    second = settings_value_refusals()

    assert first == again
    assert first.isdisjoint(second)
    assert [refusal.text for refusal in first] == [refusal.text for refusal in second]


def test_the_reading_logs_no_default_namespace_win(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_DEFAULT_NEUTRAL_PORT", "7")

    with caplog.at_level(logging.INFO):
        settings_value_refusals()
        assert caplog.messages == []
        _StoreSettings()

    assert caplog.messages == ["NEUTRAL_STORE_: port ← TAI_DEFAULT_*"]
