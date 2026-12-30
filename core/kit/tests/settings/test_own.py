"""A thing's own values: the shape derived from a settings class, and how they win over the installation's."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
from pydantic import AliasChoices, BaseModel, Field, ValidationError, model_validator
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import OwnRules, TaiBaseSettings, own_model_of, own_over


class _Prompt(BaseModel):
    text: str
    note: str | None = None


def _low_within_high(settings: _WidgetSettings) -> _WidgetSettings:
    if settings.low > settings.high:
        raise ValueError("WIDGET_LOW must not exceed WIDGET_HIGH")
    return settings


class _WidgetSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="WIDGET_")
    registry_exclude: ClassVar[bool] = True
    own_rules: ClassVar[OwnRules] = (_low_within_high,)

    low: int = Field(default=1, gt=0, description="The low mark.")
    high: int = Field(default=10, description="The high mark.")
    ratio: float | None = Field(default=None, gt=0)
    prompt: _Prompt | None = None
    label: str = Field(default="x", validation_alias=AliasChoices("WIDGET_LABEL", "WIDGET_NAME"))

    @model_validator(mode="after")
    def _marks_in_order(self) -> _WidgetSettings:
        return _low_within_high(self)


class _PlainSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="PLAINWIDGET_")
    registry_exclude: ClassVar[bool] = True

    size: int = 3


def test_every_field_is_optional_and_unset():
    own = own_model_of(_WidgetSettings)
    assert own().model_dump() == dict.fromkeys(_WidgetSettings.model_fields)


def test_a_field_keeps_its_type_constraint_and_description():
    schema = own_model_of(_WidgetSettings).model_json_schema()["properties"]
    assert schema["low"]["description"] == "The low mark."
    assert schema["low"]["anyOf"] == [{"exclusiveMinimum": 0, "type": "integer"}, {"type": "null"}]
    assert schema["ratio"]["anyOf"] == [{"exclusiveMinimum": 0, "type": "number"}, {"type": "null"}]


@pytest.mark.parametrize("values", [{"low": 0}, {"ratio": -1}, {"high": "many"}])
def test_a_value_the_field_refuses_is_refused(values: dict[str, Any]):
    with pytest.raises(ValidationError):
        own_model_of(_WidgetSettings).model_validate(values)


def test_an_unknown_key_is_refused():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        own_model_of(_WidgetSettings).model_validate({"lwo": 1})


def test_only_the_named_fields_are_in_the_shape():
    own = own_model_of(_WidgetSettings, ("high", "ratio"))
    assert list(own.model_fields) == ["high", "ratio"]
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        own.model_validate({"low": 1})


def test_a_field_read_under_env_aliases_is_set_by_its_own_name():
    own = own_model_of(_WidgetSettings).model_validate({"label": "mine"})
    assert own_over(_WidgetSettings(), own).label == "mine"


def test_the_env_sets_no_own_value(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WIDGET_LOW", "4")
    monkeypatch.setenv("LOW", "4")
    assert own_model_of(_WidgetSettings)().model_dump()["low"] is None


def test_unset_keeps_the_installations_value():
    installation = _WidgetSettings(low=2, high=5)
    assert own_over(installation, None) == installation
    assert own_over(installation, own_model_of(_WidgetSettings)()) == installation


def test_a_set_value_wins_and_the_installation_stays_as_it_was():
    installation = _WidgetSettings(low=2, high=5)
    result = own_over(installation, own_model_of(_WidgetSettings)(high=50))
    assert (result.low, result.high) == (2, 50)
    assert isinstance(result, _WidgetSettings)
    assert installation.high == 5


def test_a_falsy_value_is_a_set_value():
    own = own_model_of(_PlainSettings)(size=0)
    assert own_over(_PlainSettings(), own).size == 0


def test_a_value_that_is_a_model_stays_one():
    own = own_model_of(_WidgetSettings).model_validate({"prompt": {"text": "hello"}})
    assert own_over(_WidgetSettings(), own).prompt == _Prompt(text="hello")


def test_a_rule_is_held_over_the_own_and_the_installations_values_together():
    installation = _WidgetSettings(low=2, high=5)
    with pytest.raises(ValueError, match=r"^WIDGET_LOW must not exceed WIDGET_HIGH$"):
        own_over(installation, own_model_of(_WidgetSettings)(low=6))
    assert own_over(installation, own_model_of(_WidgetSettings)(low=6, high=7)).low == 6
