"""The respawn-class settings: which groups are of that class alone, and the env each field is bound under.

A field whose reload class is ``recycle`` or ``excluded`` takes a new value only in a respawned
process, so the env it was bound under is kept once a lifespan has bound it.
:func:`bind_respawn_class_env` binds every registered field under the
process env as it is then; after it, a field whose env var holds no binding when its group
registers is bound at that registration, under the env then. :func:`respawn_class_bindings`
takes the bindings held at one moment and :func:`restore_respawn_class_bindings` puts them back,
dropping every binding made since. Nothing else re-binds a field: a bound field keeps its binding
until one of these calls, the lifespan end (:func:`unbind_respawn_class_env` drops every binding)
or the process end.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import NamedTuple

from pydantic_settings import BaseSettings

from tai42_kit.settings.field_values import ReloadClass, present_env_value
from tai42_kit.settings.registry import (
    _REGISTRY,
    SettingsClassInfo,
    SettingsFieldInfo,
    _qualname,
    _registered_infos,
    _settings_member,
)


class _BoundField(NamedTuple):
    """A respawn-class field and the process env it was bound under."""

    group: str
    field: SettingsFieldInfo
    env: Mapping[str, str]


# Each respawn-class field of a registered group bound in this lifespan, keyed by its env var;
# ``None`` while no lifespan has bound it.
_BOUND_ENV: dict[str, _BoundField] | None = None

_RESPAWN_CLASSES: frozenset[ReloadClass] = frozenset({"recycle", "excluded"})


def _changes_only_by_respawn(cls: type[BaseSettings], seen: frozenset[str]) -> bool:
    key = _qualname(cls)
    info = _REGISTRY.get(key)
    if info is None or key in seen:
        return False
    for field in info.fields:
        if field.nested_group is None:
            if field.reload_class not in _RESPAWN_CLASSES:
                return False
            continue
        field_info = cls.model_fields.get(field.name)
        nested = None if field_info is None else _settings_member(field_info.annotation)
        if nested is None or not _changes_only_by_respawn(nested, seen | {key}):
            return False
    return True


def changes_only_by_respawn(cls: type[BaseSettings]) -> bool:
    """Whether every value of the registered settings group ``cls`` changes only by a process respawn or restart.

    True when ``cls`` is registered and every field's reload class is ``recycle`` or
    ``excluded``; a field that references a nested group is judged by that group's own
    registered fields, recursively. False for an unregistered class (a plain
    ``BaseSettings``, a ``registry_exclude`` base, a class with no fields), for a nested
    group that is unregistered or references back into the groups being judged, and
    for any ``hot`` field.
    """
    return _changes_only_by_respawn(cls, frozenset())


def _respawn_fields(info: SettingsClassInfo) -> list[SettingsFieldInfo]:
    """``info``'s respawn-class fields with an env var (a nested-group reference carries none)."""
    return [
        field
        for field in info.fields
        if field.nested_group is None and field.env_var and field.reload_class in _RESPAWN_CLASSES
    ]


def _bind_registered(info: SettingsClassInfo) -> None:
    """Bind the respawn-class fields of the group just registered that hold no binding yet; nothing while unbound."""
    if _BOUND_ENV is None:
        return
    env = dict(os.environ)
    for field in _respawn_fields(info):
        if field.env_var not in _BOUND_ENV:
            _BOUND_ENV[field.env_var] = _BoundField(info.qualname, field, env)


def bind_respawn_class_env() -> None:
    """Bind every registered respawn-class field under the process env as it is now.

    Called once a lifespan applied its env, before it builds the resources behind those values:
    a group registered later binds its own fields at its registration. Overwrites every binding
    an earlier bind recorded.
    """
    global _BOUND_ENV
    env = dict(os.environ)
    _BOUND_ENV = {
        field.env_var: _BoundField(info.qualname, field, env)
        for info in _registered_infos()
        for field in _respawn_fields(info)
    }


def unbind_respawn_class_env() -> None:
    """Drop the bound respawn-class env (a lifespan's end); nothing is bound until the next bind."""
    global _BOUND_ENV
    _BOUND_ENV = None


class RespawnClassBindings:
    """An opaque token for the respawn-class bindings held at one moment.

    Made by :func:`respawn_class_bindings` and read only by :func:`restore_respawn_class_bindings`.
    """

    __slots__ = ("_bound",)

    _bound: Mapping[str, _BoundField] | None

    @classmethod
    def _holding(cls, bound: Mapping[str, _BoundField] | None) -> RespawnClassBindings:
        """A token holding ``bound``: the respawn-class bindings, ``None`` while no lifespan has bound them."""
        token = cls.__new__(cls)
        token._bound = bound
        return token


def respawn_class_bindings() -> RespawnClassBindings:
    """The respawn-class bindings held now, for :func:`restore_respawn_class_bindings` to put back."""
    return RespawnClassBindings._holding(None if _BOUND_ENV is None else dict(_BOUND_ENV))


def restore_respawn_class_bindings(bindings: RespawnClassBindings) -> None:
    """Put back the respawn-class bindings ``bindings`` holds, dropping every binding made since.

    A field that first bound since is bound again when its group next registers, under the env then.
    """
    global _BOUND_ENV
    _BOUND_ENV = None if bindings._bound is None else dict(bindings._bound)


def respawn_class_env_drift() -> frozenset[str]:
    """The env vars of the bound respawn-class fields whose value now differs from the value they were bound under.

    Each value is read as the settings layer reads it, from the process env now and from the env
    the field was bound under: under every name that sets the field
    (:func:`~tai42_kit.settings.settings_field_env_value`) and, where none does, under the
    ``TAI_DEFAULT_*`` var it falls back to. The env var named is the field's own. Such a value
    takes effect only in a respawned process. Empty while nothing is bound.
    """
    from tai42_kit.settings.env_names import settings_field_env_value

    if _BOUND_ENV is None:
        return frozenset()

    def value_in(env: Mapping[str, str], bound: _BoundField) -> str | None:
        value = settings_field_env_value(env, bound.group, bound.field)
        default_var = bound.field.default_namespace_var
        return present_env_value(env, default_var) if value is None and default_var is not None else value

    return frozenset(
        var for var, bound in _BOUND_ENV.items() if value_in(os.environ, bound) != value_in(bound.env, bound)
    )
