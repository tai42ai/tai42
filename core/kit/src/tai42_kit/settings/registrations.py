"""What a module's import registers in the settings package, taken at one moment and put back.

An import registers its settings groups, declared env readers, cached accessors and reset hooks by
name, and binds its respawn-class fields. A caller that imports modules under a proposed env and a
proposed manifest and then gives them up takes the registrations with :func:`settings_registrations`
before and puts them back with :func:`restore_settings_registrations` after, so the package is left
as it was found. A module imported meanwhile stays cached, so its groups do not register at a later
import of it: :func:`~tai42_kit.settings.register_settings_again` registers them.
"""

from __future__ import annotations

from collections.abc import Mapping

from tai42_kit.settings.cache_registry import (
    _cache_registrations,
    _CacheRegistrations,
    _restore_cache_registrations,
)
from tai42_kit.settings.reader_descriptions import _declarations, _restore_declarations
from tai42_kit.settings.registry import SettingsClassInfo, _group_registrations, _restore_group_registrations
from tai42_kit.settings.respawn_class_env import (
    RespawnClassBindings,
    respawn_class_bindings,
    restore_respawn_class_bindings,
)


class SettingsRegistrations:
    """An opaque token for what is registered in the settings package at one moment.

    Made by :func:`settings_registrations` and read only by :func:`restore_settings_registrations`.
    """

    __slots__ = ("_bindings", "_cached", "_declared", "_groups")

    _groups: Mapping[str, SettingsClassInfo]
    _declared: Mapping[str, SettingsClassInfo]
    _bindings: RespawnClassBindings
    _cached: _CacheRegistrations

    @classmethod
    def _taken(cls) -> SettingsRegistrations:
        """A token holding the registrations as they stand now."""
        token = cls.__new__(cls)
        token._groups = _group_registrations()
        token._declared = _declarations()
        token._bindings = respawn_class_bindings()
        token._cached = _cache_registrations()
        return token


def settings_registrations() -> SettingsRegistrations:
    """What is registered in the settings package now, for :func:`restore_settings_registrations` to put back."""
    return SettingsRegistrations._taken()


def restore_settings_registrations(registrations: SettingsRegistrations) -> None:
    """Put back what ``registrations`` holds, no listener called.

    The settings groups, the declared env readers and the respawn-class bindings become exactly those
    held. A group first registered since leaves the registry until its class is defined again (a module
    re-import) or :func:`~tai42_kit.settings.register_settings_again` registers it. Each cached accessor
    held builds with the constructor it had, its values dropped where that one was replaced, and each
    reset hook held is the function it was; an accessor or a hook first registered since stays.
    """
    _restore_group_registrations(registrations._groups)
    _restore_declarations(registrations._declared)
    restore_respawn_class_bindings(registrations._bindings)
    _restore_cache_registrations(registrations._cached)
