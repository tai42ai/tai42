"""What a module's import registers in the settings package, taken at one moment and put back whole.

A re-import is a second definition under the same qualified names, as a changed module makes it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import ClassVar, NamedTuple

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict

from tai42_kit.settings import (
    ReloadClass,
    TaiBaseSettings,
    bind_respawn_class_env,
    cache_registry,
    declare_env_reader,
    env_readers,
    keyed_settings_cache,
    on_env_reader_described,
    on_settings_registered,
    reader_descriptions,
    register_settings_reset,
    registered_settings,
    registry,
    reset_all_settings,
    respawn_class_env_drift,
    restore_settings_registrations,
    settings_cache,
    settings_registrations,
)
from tai42_kit.settings.registry import registered_only


@pytest.fixture(autouse=True)
def _own_registrations(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every test with nothing registered in the settings package, then restore what was."""
    monkeypatch.setattr(cache_registry, "_CACHE_CLEARS", {})
    monkeypatch.setattr(cache_registry, "_RESET_HOOKS", {})
    monkeypatch.setattr(reader_descriptions, "_DECLARED", {})
    monkeypatch.setattr(reader_descriptions, "_DESCRIBED_LISTENERS", [])
    monkeypatch.setattr(registry, "_REGISTRATION_LISTENERS", [])
    with registered_only():
        yield


class _Imported(NamedTuple):
    """What one import of the probe module leaves its holder."""

    settings: Callable[[], BaseSettings]
    keyed: Callable[[str], BaseSettings]


def _import_probe(version: str, resets: list[str]) -> _Imported:
    """Define the probe module's registrations; ``version`` is what tells this import's from another's."""

    class ProbeSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROBE_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        made_by: str = version

    class ProbeReader(BaseSettings):
        model_config = SettingsConfigDict(env_prefix=f"PROBEREADER_{version}_")

        url: str = ""

    declare_env_reader(ProbeReader)

    @settings_cache
    def probe_settings() -> BaseSettings:
        return ProbeSettings()

    @keyed_settings_cache
    def probe_keyed(_key: str) -> BaseSettings:
        return ProbeSettings()

    @register_settings_reset
    def probe_reset() -> None:
        resets.append(version)

    return _Imported(probe_settings, probe_keyed)


def _import_later(resets: list[str]) -> _Imported:
    """Define a module's registrations under names nothing registered before."""

    class LaterSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="LATER_")
        reload_class: ClassVar[ReloadClass] = "recycle"

        url: str = ""

    class LaterReader(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="LATERREADER_")

        url: str = ""

    declare_env_reader(LaterReader)

    @settings_cache
    def later_settings() -> BaseSettings:
        return LaterSettings()

    @keyed_settings_cache
    def later_keyed(_key: str) -> BaseSettings:
        return LaterSettings()

    @register_settings_reset
    def later_reset() -> None:
        resets.append("later")

    return _Imported(later_settings, later_keyed)


def test_a_restore_puts_back_the_groups_and_the_declared_readers_and_calls_no_listener() -> None:
    _import_probe("first", [])
    groups, readers = registered_settings(), env_readers()
    before = settings_registrations()
    _import_probe("second", [])
    _import_later([])
    assert registered_settings() != groups
    assert env_readers() != readers
    called: list[str] = []
    on_settings_registered(lambda info: called.append(info.name))
    on_env_reader_described(lambda reader: called.append(reader.qualname))

    restore_settings_registrations(before)

    assert registered_settings() == groups
    assert env_readers() == readers
    assert called == []


def test_a_restore_puts_back_the_respawn_class_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBE_MADE_BY", "a")
    _import_probe("first", [])
    bind_respawn_class_env()
    before = settings_registrations()
    monkeypatch.setenv("PROBE_MADE_BY", "b")
    monkeypatch.setenv("LATER_URL", "b")
    _import_later([])
    bind_respawn_class_env()
    monkeypatch.delenv("LATER_URL")
    assert respawn_class_env_drift() == {"LATER_URL"}

    restore_settings_registrations(before)

    assert respawn_class_env_drift() == {"PROBE_MADE_BY"}


def test_a_restore_binds_each_accessor_to_its_earlier_constructor_with_its_values_dropped() -> None:
    live = _import_probe("first", [])
    before = settings_registrations()
    _import_probe("second", [])
    assert [live.settings().model_dump(), live.keyed("k").model_dump()] == [{"made_by": "second"}] * 2

    restore_settings_registrations(before)

    assert [live.settings().model_dump(), live.keyed("k").model_dump()] == [{"made_by": "first"}] * 2


def test_a_restore_keeps_the_values_of_an_accessor_nothing_replaced() -> None:
    live = _import_probe("first", [])
    kept, kept_keyed = live.settings(), live.keyed("k")

    restore_settings_registrations(settings_registrations())

    assert live.settings() is kept
    assert live.keyed("k") is kept_keyed


def test_a_restore_sets_the_earlier_reset_hook_back() -> None:
    resets: list[str] = []
    _import_probe("first", resets)
    before = settings_registrations()
    _import_probe("second", resets)

    restore_settings_registrations(before)
    reset_all_settings()

    assert resets == ["first"]


def test_an_accessor_and_a_hook_first_registered_since_stay_registered() -> None:
    resets: list[str] = []
    before = settings_registrations()
    later = _import_later(resets)
    kept, kept_keyed = later.settings(), later.keyed("k")

    restore_settings_registrations(before)
    reset_all_settings()

    assert resets == ["later"]
    assert later.settings() is not kept
    assert later.keyed("k") is not kept_keyed
