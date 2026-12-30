"""What the settings a process reads refuse of its env: each refusal names its group, its env var and no secret."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType
from typing import ClassVar, Self

import pytest
from pydantic import AliasChoices, BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tai42_kit.settings import (
    DefaultNamespaceMixin,
    TaiBaseSettings,
    declare_env_reader,
    env_file_reads_suspended,
    judged_settings_env,
    settings_value_refusals,
)
from tai42_kit.settings.reader_descriptions import declarations_kept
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


class _InnerSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_IN_")

    names: list[str] = Field(default_factory=list)


# The inner group under a name a class of its own name can nest it by.
_NESTED = _InnerSettings


class _SameFieldSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_OUT_")

    names: list[str] = Field(default_factory=list)
    inner: _InnerSettings = Field(default_factory=_InnerSettings)


class _NoSuchFieldSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_OUT_")

    inner: _InnerSettings = Field(default_factory=_InnerSettings)


class _ReaderPart(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEUTRAL_READER_PART_")

    size: int = 1


class _ReaderEntry(BaseModel):
    limit: int = 1


class _Reader(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEUTRAL_READER_",
        env_file="neutral.env",
        env_nested_delimiter="__",
        extra="ignore",
        nested_model_default_partial_update=True,
    )

    part: _ReaderPart = _ReaderPart()
    port: int = 1
    entries: dict[str, _ReaderEntry] = Field(default_factory=dict)


class _TwoFileReader(_Reader):
    model_config = SettingsConfigDict(env_file=("neutral.env", "second.env"))


class _UnregisteredSettings(TaiBaseSettings):
    registry_exclude: ClassVar[bool] = True

    model_config = SettingsConfigDict(env_prefix="NEUTRAL_UNREGISTERED_")

    port: int = 1


@pytest.fixture(autouse=True)
def _neutral_groups() -> Iterator[None]:
    with declarations_kept(), registered_only(_StoreSettings, _NeutralSettings, _RequiredSettings, _FaultySettings):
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


def test_a_nested_group_s_refusal_names_its_own_variable_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(_refused(monkeypatch, {"NEUTRAL_STORE_PORT": "x"})) == {f"NEUTRAL_STORE_PORT: {_NOT_AN_INTEGER}"}


def test_a_nested_group_s_refusal_is_one_of_each_group_built_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEUTRAL_STORE_PORT", "x")

    refusals = settings_value_refusals()

    assert {(refusal.group, refusal.variable) for refusal in refusals} == {
        (_StoreSettings, "NEUTRAL_STORE_PORT"),
        (_NeutralSettings, "NEUTRAL_STORE_PORT"),
    }


def test_a_refusal_of_a_group_as_a_whole_names_no_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEUTRAL_LOW", "9")

    refusals = settings_value_refusals()

    assert [(refusal.group, refusal.variable) for refusal in refusals] == [(_NeutralSettings, None)]


@pytest.mark.parametrize(
    ("outer", "outer_env"),
    [
        (_SameFieldSettings, {}),
        (_SameFieldSettings, {"NEUTRAL_OUT_NAMES": '["a"]'}),
        (_NoSuchFieldSettings, {}),
    ],
    ids=["the outer's field unset", "the outer's field good JSON", "no such field in the outer"],
)
def test_a_nested_group_s_value_that_is_not_json_names_its_variable_alone(
    monkeypatch: pytest.MonkeyPatch, outer: type[TaiBaseSettings], outer_env: dict[str, str]
) -> None:
    with registered_only(_InnerSettings, outer):
        assert set(_refused(monkeypatch, {"NEUTRAL_IN_NAMES": "a,b", **outer_env})) == {
            "NEUTRAL_IN_NAMES: not valid JSON"
        }


def test_a_group_nesting_one_of_its_own_name_is_read_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    def named_alike() -> type[TaiBaseSettings]:
        class _InnerSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_OUT_")

            inner: _NESTED = Field(default_factory=_NESTED)

        return _InnerSettings

    with registered_only(_InnerSettings, named_alike()):
        assert set(_refused(monkeypatch, {"NEUTRAL_IN_NAMES": "a,b"})) == {
            "NEUTRAL_IN_NAMES: not valid JSON",
            '_InnerSettings: error parsing value for field "names" from source "EnvSettingsSource"',
        }


def test_a_nested_group_s_json_name_is_named_with_the_path_inside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _refused(monkeypatch, {"NEUTRAL_STORE": '{"port": "x"}'}) == [
        "NEUTRAL_STORE: port: the value is refused (int_parsing)"
    ]


def test_a_value_of_the_default_namespace_is_named_by_its_shared_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(_refused(monkeypatch, {"TAI_DEFAULT_NEUTRAL_PORT": "x"})) == {
        f"TAI_DEFAULT_NEUTRAL_PORT: {_NOT_AN_INTEGER}"
    }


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

    assert {refusal.text for refusal in refusals} == {line}
    assert "hunter2" not in repr(refusals)


def _load_plugin(monkeypatch: pytest.MonkeyPatch, class_name: str, modes: str) -> None:
    """Load ``neutral_plugin`` holding one group, ``class_name``, whose mode is one of ``modes``."""
    module = ModuleType("neutral_plugin")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(
        "from typing import Literal\n"
        "from pydantic_settings import SettingsConfigDict\n"
        "from tai42_kit.settings import TaiBaseSettings\n"
        f"class {class_name}(TaiBaseSettings):\n"
        "    model_config = SettingsConfigDict(env_prefix='NEUTRAL_PLUGIN_')\n"
        f"    mode: Literal[{modes}] = 'a'\n",
        module.__dict__,
    )


def test_a_class_its_module_no_longer_holds_judges_nothing_and_the_new_one_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_plugin(monkeypatch, "FirstSettings", "'a', 'b'")
    assert _refused(monkeypatch, {"NEUTRAL_PLUGIN_MODE": "c"}) == ["NEUTRAL_PLUGIN_MODE: Input should be 'a' or 'b'"]

    _load_plugin(monkeypatch, "SecondSettings", "'a', 'b', 'c'")

    assert _refused(monkeypatch, {"NEUTRAL_PLUGIN_MODE": "c"}) == []
    assert _refused(monkeypatch, {"NEUTRAL_PLUGIN_MODE": "z"}) == [
        "NEUTRAL_PLUGIN_MODE: Input should be 'a', 'b' or 'c'"
    ]


def test_a_class_of_a_dropped_module_judges_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _load_plugin(monkeypatch, "FirstSettings", "'a', 'b'")

    monkeypatch.delitem(sys.modules, "neutral_plugin")

    assert _refused(monkeypatch, {"NEUTRAL_PLUGIN_MODE": "c"}) == []


def test_the_reading_logs_no_default_namespace_win(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_DEFAULT_NEUTRAL_PORT", "7")

    with caplog.at_level(logging.INFO):
        settings_value_refusals()
        assert caplog.messages == []
        _StoreSettings()

    assert caplog.messages == ["NEUTRAL_STORE_: port ← TAI_DEFAULT_*"]


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("NEUTRAL_READER_PORT", f"NEUTRAL_READER_PORT: {_NOT_AN_INTEGER}"),
        ("NEUTRAL_READER_PART_SIZE", f"NEUTRAL_READER_PART_SIZE: {_NOT_AN_INTEGER}"),
        ("NEUTRAL_READER_PART__SIZE", "NEUTRAL_READER_PART__SIZE: the value is refused (int_parsing)"),
        ("NEUTRAL_READER_ENTRIES__One__LIMIT", f"NEUTRAL_READER_ENTRIES__ONE__LIMIT: {_NOT_AN_INTEGER}"),
    ],
    ids=[
        "its own",
        "its nested reader's",
        "its nested reader's by the delimited name",
        "a mapping's by the delimited name",
    ],
)
def test_a_declared_reader_s_value_is_refused_naming_its_variable(
    monkeypatch: pytest.MonkeyPatch, name: str, line: str
) -> None:
    declare_env_reader(_Reader)

    assert _refused(monkeypatch, {name: "x"}) == [line]
    assert _refused(monkeypatch, {name: "2"}) == []


def test_a_part_refused_in_the_json_name_is_named_by_it_beside_a_good_delimited_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    declare_env_reader(_Reader)

    env = {"NEUTRAL_READER_PART": '{"size": "x"}', "NEUTRAL_READER_ENTRIES__ONE__LIMIT": "2"}

    assert _refused(monkeypatch, env) == ["NEUTRAL_READER_PART: size: the value is refused (int_parsing)"]


_ENTRIES = "NEUTRAL_READER_ENTRIES"


@pytest.mark.parametrize(
    ("env", "line"),
    [
        (
            {f"{_ENTRIES}__ONE__LIMIT": "5", f"{_ENTRIES}__ONE": '{"limit": "x"}'},
            f"{_ENTRIES}__ONE: {_NOT_AN_INTEGER}",
        ),
        (
            {f"{_ENTRIES}__ONE": '{"limit": 5}', f"{_ENTRIES}__ONE__LIMIT": "x"},
            f"{_ENTRIES}__ONE__LIMIT: {_NOT_AN_INTEGER}",
        ),
        (
            {_ENTRIES: '{"One": {"limit": "x"}}', f"{_ENTRIES}__ONE__LIMIT": "5"},
            f"{_ENTRIES}: {_NOT_AN_INTEGER}",
        ),
    ],
    ids=["the shorter name wins", "the longer name wins", "two spellings are two entries"],
)
def test_of_two_names_that_set_one_part_the_one_holding_the_refused_value_is_named(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], line: str
) -> None:
    declare_env_reader(_Reader)

    assert _refused(monkeypatch, env) == [line]


@pytest.mark.parametrize("reader", [_Reader, _TwoFileReader], ids=["one env file", "two env files"])
def test_a_declared_reader_s_env_file_is_read_unless_its_reads_are_suspended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reader: type[BaseSettings]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "neutral.env").write_text("NEUTRAL_READER_PORT=x\n")
    declare_env_reader(reader)

    assert _refused(monkeypatch, {}) == [f"NEUTRAL_READER_PORT: {_NOT_AN_INTEGER}"]
    with env_file_reads_suspended("neutral.env"):
        assert _refused(monkeypatch, {}) == []


def test_a_declared_reader_s_env_file_interpolates_the_judged_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "neutral.env").write_text("NEUTRAL_READER_PORT=${NEUTRAL_VALUE}\n")
    monkeypatch.setenv("NEUTRAL_VALUE", "2")
    declare_env_reader(_Reader)

    assert settings_value_refusals() == frozenset()
    with judged_settings_env({"NEUTRAL_VALUE": "x"}):
        assert [refusal.text for refusal in settings_value_refusals()] == [f"NEUTRAL_READER_PORT: {_NOT_AN_INTEGER}"]


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("NEUTRAL_SIZE", f"NEUTRAL_SIZE: {_NOT_AN_INTEGER}"),
        ("NEUTRAL_NAMES", "NEUTRAL_NAMES: not valid JSON"),
        ("NEUTRAL_SECOND", f"NEUTRAL_SECOND: {_NOT_AN_INTEGER}"),
        ("TAI_DEFAULT_NEUTRAL_PORT", f"TAI_DEFAULT_NEUTRAL_PORT: {_NOT_AN_INTEGER}"),
        ("NEUTRAL_READER_PORT", f"NEUTRAL_READER_PORT: {_NOT_AN_INTEGER}"),
        ("NEUTRAL_READER_PART__SIZE", "NEUTRAL_READER_PART__SIZE: the value is refused (int_parsing)"),
    ],
    ids=["a group's", "undecoded", "second name", "the default namespace's", "a reader's", "a reader's delimited"],
)
def test_the_env_judged_in_the_block_is_the_one_refused(monkeypatch: pytest.MonkeyPatch, name: str, line: str) -> None:
    declare_env_reader(_Reader)

    with judged_settings_env({name: "x"}):
        assert {refusal.text for refusal in settings_value_refusals()} == {line}
    monkeypatch.setenv(name, "x")
    with judged_settings_env({}):
        assert settings_value_refusals() == frozenset()


def test_a_reader_s_refusal_in_the_block_names_the_declared_class() -> None:
    declare_env_reader(_Reader)

    with judged_settings_env({"NEUTRAL_READER_PORT": "x"}):
        assert [refusal.group for refusal in settings_value_refusals()] == [_Reader]


def test_a_reader_whose_declaration_was_dropped_judges_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = {"NEUTRAL_READER_PORT": "x", "NEUTRAL_READER_PART_SIZE": "x"}
    declare_env_reader(_ReaderPart)

    with declarations_kept():
        declare_env_reader(_Reader)
        assert len(_refused(monkeypatch, bad)) == 2

    assert _refused(monkeypatch, bad) == [f"NEUTRAL_READER_PART_SIZE: {_NOT_AN_INTEGER}"]


def test_a_class_the_caller_hands_over_is_read_beside_the_registered_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEUTRAL_UNREGISTERED_PORT", "x")
    monkeypatch.setenv("NEUTRAL_SIZE", "x")

    assert {refusal.variable for refusal in settings_value_refusals()} == {"NEUTRAL_SIZE"}
    assert {refusal.variable for refusal in settings_value_refusals([_UnregisteredSettings])} == {
        "NEUTRAL_SIZE",
        "NEUTRAL_UNREGISTERED_PORT",
    }
