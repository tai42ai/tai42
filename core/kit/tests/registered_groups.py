"""The settings groups the registry holds, looked up by class name."""

from __future__ import annotations

from tai42_kit.settings import SettingsClassInfo, SettingsFieldInfo, registered_settings


def registered_group(name: str) -> SettingsClassInfo:
    """The registered settings group whose class is named ``name``; none registered fails the test."""
    for info in registered_settings():
        if info.name == name:
            return info
    raise AssertionError(f"group {name!r} not registered")


def registered_fields(name: str) -> dict[str, SettingsFieldInfo]:
    """The fields of the registered settings group named ``name``, by field name."""
    return {field.name: field for field in registered_group(name).fields}
