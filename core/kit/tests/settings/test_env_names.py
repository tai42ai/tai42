"""Which registered settings fields an env name sets, and the value an env gives a field.

Both as pydantic-settings reads env names.
"""

import json
from typing import Annotated

import pytest
from pydantic import AliasChoices, BaseModel, Field, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict

from tai42_kit.settings import (
    SettingsFieldRef,
    TaiBaseSettings,
    registered_settings,
    settings_field_env_value,
    settings_fields_set_by,
)
from tai42_kit.settings.registry import registered_only


@pytest.fixture(autouse=True)
def _clean_registry():
    """Run every test on an empty registry, then restore the registrations it replaced."""
    with registered_only():
        yield


def _groups() -> tuple[type[TaiBaseSettings], type[TaiBaseSettings]]:
    """A connection group nested in a group with a nested delimiter and an object field."""

    class NamesConnSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NAMES_CONN_")

        url: str = ""
        timeout: int = Field(default=5, validation_alias=AliasChoices("NAMES_CONN_TIMEOUT", "NAMES_WAIT"))

    class NamesSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NAMES_", env_nested_delimiter="__")

        conn: NamesConnSettings = Field(default_factory=NamesConnSettings)
        families: dict[str, dict[str, int]] = Field(default_factory=dict)
        level: str = "INFO"

    return NamesConnSettings, NamesSettings


def _ref(cls: type[TaiBaseSettings], field: str) -> SettingsFieldRef:
    return SettingsFieldRef(f"{cls.__module__}.{cls.__qualname__}", field)


def _info(cls: type[TaiBaseSettings], field: str):
    qualname = f"{cls.__module__}.{cls.__qualname__}"
    info = next(info for info in registered_settings() if info.qualname == qualname)
    return qualname, next(f for f in info.fields if f.name == field)


def test_a_field_s_own_names_set_it_under_every_spelling():
    conn, _parent = _groups()

    assert settings_fields_set_by("names_conn_url") == {_ref(conn, "url")}
    assert settings_fields_set_by("NAMES_WAIT") == {_ref(conn, "timeout")}


def test_a_nested_group_s_json_name_sets_every_field_of_the_group():
    conn, _parent = _groups()

    assert settings_fields_set_by("NAMES_CONN") == {_ref(conn, "url"), _ref(conn, "timeout")}


def test_a_delimited_name_sets_the_field_its_path_names():
    conn, parent = _groups()

    assert settings_fields_set_by("NAMES_CONN__URL") == {_ref(conn, "url")}
    assert settings_fields_set_by("names_conn__names_wait") == {_ref(conn, "timeout")}
    assert settings_fields_set_by("NAMES_FAMILIES__EVENTS__LIMIT") == {_ref(parent, "families")}


def test_a_name_that_sets_no_field_sets_nothing():
    _groups()

    assert settings_fields_set_by("NAMES_CONN__NOPE") == frozenset()
    assert settings_fields_set_by("NAMES_LEVEL__X") == frozenset()
    assert settings_fields_set_by("OTHER_URL") == frozenset()


@pytest.mark.parametrize(
    "env",
    [
        {"NAMES_CONN_URL": "own"},
        {"NAMES_CONN_URL": "own", "NAMES_CONN": json.dumps({"url": "json"})},
        {"NAMES_CONN": json.dumps({"url": "json"}), "NAMES_CONN__URL": "delimited"},
        {"names_conn__url": "delimited"},
        {"NAMES_CONN_URL": ""},
    ],
)
def test_a_field_s_value_is_the_one_the_settings_layer_reads(monkeypatch, env):
    conn, parent = _groups()
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    read = parent().model_dump()["conn"]["url"]

    assert settings_field_env_value(env, *_info(conn, "url")) == (read or None)


def test_an_object_field_s_value_merges_its_json_and_delimited_names(monkeypatch):
    _conn, parent = _groups()
    env = {"NAMES_FAMILIES": json.dumps({"events": {"limit": 5, "window": 60}}), "NAMES_FAMILIES__EVENTS__LIMIT": "9"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    value = settings_field_env_value(env, *_info(parent, "families"))

    assert value is not None
    assert json.loads(value) == {"events": {"limit": 9, "window": 60}}
    assert parent().model_dump()["families"] == {"events": {"limit": 9, "window": 60}}


class _Caps(BaseModel):
    limit: int = 1
    burst: int = 1


@pytest.mark.parametrize("names", [("EVENTS", "EVENTS__BURST"), ("EVENTS__BURST", "EVENTS")])
def test_an_object_given_whole_below_its_field_s_name_is_read_with_the_names_below_it(monkeypatch, names):
    class CapsSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NAMESCAPS_", env_nested_delimiter="__")

        families: dict[str, _Caps] = Field(default_factory=dict)

    given = {"EVENTS": json.dumps({"limit": 10}), "EVENTS__BURST": "5"}
    env = {f"NAMESCAPS_FAMILIES__{name}": given[name] for name in names}
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    value = settings_field_env_value(env, *_info(CapsSettings, "families"))

    assert value is not None
    read = {kind: _Caps.model_validate(caps) for kind, caps in json.loads(value).items()}
    assert read["events"].limit == 10
    assert read == CapsSettings().families


def test_an_object_name_set_above_the_name_below_it_keeps_both(monkeypatch):
    _conn, parent = _groups()
    env = {"NAMES_FAMILIES__EVENTS__BURST": "5", "NAMES_FAMILIES": json.dumps({"events": {"limit": 10}})}
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    value = settings_field_env_value(env, *_info(parent, "families"))

    assert value is not None
    assert json.loads(value) == {"events": {"limit": 10, "burst": 5}}
    assert parent().model_dump()["families"] == {"events": {"limit": 10, "burst": 5}}


@pytest.mark.parametrize("member", ["URL", "Url", "url"])
def test_a_member_of_a_nested_group_s_json_is_read_whatever_its_case(monkeypatch, member):
    conn, parent = _groups()
    env = {"NAMES_CONN": json.dumps({member: "json"})}
    monkeypatch.setenv("NAMES_CONN", env["NAMES_CONN"])

    assert parent().model_dump()["conn"]["url"] == "json"
    assert settings_field_env_value(env, *_info(conn, "url")) == "json"


def test_a_member_named_by_its_alias_is_read_whatever_its_case(monkeypatch):
    conn, parent = _groups()
    env = {"NAMES_CONN": json.dumps({"names_wait": 9})}
    monkeypatch.setenv("NAMES_CONN", env["NAMES_CONN"])

    assert parent().model_dump()["conn"]["timeout"] == 9
    assert settings_field_env_value(env, *_info(conn, "timeout")) == "9"


def test_a_plain_text_list_in_a_group_with_a_nested_delimiter_is_read_as_its_text(monkeypatch):
    class HostsSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NAMESPLAIN_", env_nested_delimiter="__")

        hosts: Annotated[list[str], NoDecode] = Field(default_factory=list)

        @field_validator("hosts", mode="before")
        @classmethod
        def _split(cls, value):
            return value.split(",") if isinstance(value, str) else value

    monkeypatch.setenv("NAMESPLAIN_HOSTS", "a,b")

    assert HostsSettings().hosts == ["a", "b"]
    assert settings_field_env_value({"NAMESPLAIN_HOSTS": "a,b"}, *_info(HostsSettings, "hosts")) == "a,b"


def test_a_name_whose_value_must_be_json_and_is_not_raises():
    conn, _parent = _groups()

    with pytest.raises(ValueError, match="NAMES_CONN"):
        settings_field_env_value({"NAMES_CONN": "not json"}, *_info(conn, "url"))


def test_a_nested_group_reference_holds_no_value_of_its_own():
    _conn, parent = _groups()

    with pytest.raises(ValueError, match="references a nested group"):
        settings_field_env_value({}, *_info(parent, "conn"))


def test_each_registry_that_replaced_another_is_read_by_its_own_names():
    for turn in range(10):
        prefix = f"TURN{turn}_"

        class TurnSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix=prefix)

            url: str = ""

        with registered_only(TurnSettings):
            assert settings_fields_set_by(f"{prefix}URL") == {_ref(TurnSettings, "url")}
