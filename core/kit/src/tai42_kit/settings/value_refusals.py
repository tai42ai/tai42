"""What the settings a process reads refuse of its env, each refusal naming its env var and no secret.

Three kinds of settings class are read: the registered groups, the declared env readers
(:func:`~tai42_kit.settings.declare_env_reader`) and the classes the caller hands over, which are
in neither store. Every one whose code is loaded is built, past the cached accessors, from the settings
env at the call (:func:`~tai42_kit.settings.judged_env.settings_env`), so a caller that judges an
env learns what a process started on it could not read.

A required setting the env leaves unset is no refusal: its feature is not configured, and says so
at use. A feature is so switched on and off one setting at a time.
"""

import json
import operator
import os
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cache
from json import JSONDecodeError
from typing import Any

from pydantic import ValidationError, create_model
from pydantic_core import ErrorDetails
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsError

from tai42_kit.model_refusals import _declared_path, _refusal
from tai42_kit.settings.base import TaiBaseSettings
from tai42_kit.settings.default_namespace import default_wins_unlogged
from tai42_kit.settings.env_file import TaiDotEnvSettingsSource, env_file_in_effect
from tai42_kit.settings.field_values import fold_env_name, present_env_value
from tai42_kit.settings.judged_env import reading_settings_env, settings_env
from tai42_kit.settings.reader_descriptions import _declared_infos
from tai42_kit.settings.registry import (
    SettingsClassInfo,
    SettingsFieldInfo,
    _extract,
    _registered_infos,
    _settings_class_of,
)


@dataclass(frozen=True)
class SettingValueRefusal:
    """One refusal: the group that cannot be read, the env var it names, ``None`` where it names a group, its text.

    ``group`` is the settings class that was built, since two classes can share a name. A group
    nested in others is built with each of them, so its one fault is a refusal of each.
    """

    group: type[BaseSettings]
    variable: str | None
    text: str


def settings_value_refusals(unregistered: Iterable[type[BaseSettings]] = ()) -> frozenset[SettingValueRefusal]:
    """What the settings this process reads refuse of the settings env as it is now; empty when every group reads it.

    The groups are the registered ones, the declared env readers and ``unregistered``, the settings
    classes the caller knows to be read and to be in neither store.

    A refusal's text starts with what it names: ``<env var>: <the rule>``, the env var the one the
    value was read from (a ``TAI_DEFAULT_*`` one where the setting fell back to it, a delimited one
    where it set a part of the setting), or
    ``<group>: <the rule>`` where the group refuses its settings as a whole. An unset required
    setting has none. A group whose module is not loaded, or no longer holds its class, is not
    read: the loaded code holds another class, or none. The rule is worded as
    :func:`~tai42_kit.model_refusals.refusals_text` words it; a secret setting's, and a nested
    group's read from its one JSON name, is the rule's name alone, since a validator's own text can
    quote the value.
    """
    described = [*_registered_infos(), *_declared_infos(), *map(_described, unregistered)]
    infos = [info for info in described if _is_loaded(info)]
    groups = {info.name: info for info in infos}
    refusals: set[SettingValueRefusal] = set()
    with default_wins_unlogged():
        for info in infos:
            group = _settings_class_of(info)
            try:
                _read(group)
            except ValidationError as exc:
                # A nested group built as a field's default refuses under its own title.
                refused = info if exc.title == info.name else groups.get(exc.title, info)
                refusals.update(_model_refusals(group, refused, exc))
            except SettingsError as exc:
                refusals.add(_undecoded_refusal(info, groups, exc))
            except Exception as exc:  # a group no process can build is refused, whatever its validator raised
                text = f"{info.name}: cannot be read ({type(exc).__name__})"
                refusals.add(SettingValueRefusal(group, None, text))
    return frozenset(refusals)


@cache
def _described(cls: type[BaseSettings]) -> SettingsClassInfo:
    """The description of ``cls``, made once for the class."""
    return _extract(cls)


def _read(cls: type[BaseSettings]) -> None:
    """Build ``cls`` from the settings env as it is now."""
    reader = cls if issubclass(cls, TaiBaseSettings) else _settings_env_reader(cls)
    reader()


class _SettingsEnvSources(BaseSettings):
    """Gives a settings class that is no :class:`TaiBaseSettings` the kit's env and dotenv sources.

    The framework's own sources read ``os.environ`` alone, and know no env file whose reads are suspended.
    """

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """The class's own sources, its env source and its env files read under the settings env."""
        declared = settings_cls.model_config.get("env_file") or ()
        files = [declared] if isinstance(declared, str | os.PathLike) else declared
        dotenv = TaiDotEnvSettingsSource(
            settings_cls,
            env_file=[file for file in files if env_file_in_effect(file) is not None],
            _init_state=dotenv_settings._init_state,
        )
        return super().settings_customise_sources(
            settings_cls,
            init_settings,
            reading_settings_env(env_settings),
            dotenv,
            file_secret_settings,
        )


@cache
def _settings_env_reader(cls: type[BaseSettings]) -> type[BaseSettings]:
    """``cls`` under its own name with :class:`_SettingsEnvSources`, made once for the class."""
    return create_model(cls.__name__, __base__=(_SettingsEnvSources, cls), __module__=cls.__module__)


def _model_refusals(
    group: type[BaseSettings], info: SettingsClassInfo, exc: ValidationError
) -> Iterator[SettingValueRefusal]:
    """The refusals ``exc`` makes of the group ``info`` while ``group`` is built, an unset required setting left out."""
    fields = _fields_by_place(info)
    for error in exc.errors(include_url=False):
        loc = error["loc"]
        if error["type"] == "missing" and len(loc) == 1:
            continue
        refused = fields.get(fold_env_name(str(loc[0]))) if loc else None
        if refused is None:
            yield SettingValueRefusal(group, None, _refusal(info.name, error))
        else:
            variable, named = _variable_at(info, refused, error)
            yield SettingValueRefusal(group, variable, f"{variable}: {_field_rule(info, refused, error, named)}")


def _fields_by_place(info: SettingsClassInfo) -> Mapping[str, SettingsFieldInfo]:
    """The group's fields by each name an error can place them at, folded: an accepted env name or the field name."""
    by_place = {fold_env_name(name): own for own in info.fields for name in own.accepted_env_vars}
    return by_place | {fold_env_name(own.name): own for own in info.fields}


def _variable_at(info: SettingsClassInfo, own: SettingsFieldInfo, error: ErrorDetails) -> tuple[str, int]:
    """The env var the value ``error`` refuses in ``own`` is read from now, and how many steps of its place it names.

    A part of a setting is set by a delimited name (``<env var><delimiter><step>…``) or inside the
    JSON of a name above it, and which of two wins follows the env's order: the variable is the
    longest set one that holds the refused value, or the longest set one where none holds it whole.
    """
    place = error["loc"][1:]
    set_names = [*_delimited_names(info, own, place), (_variable(own), 0)]
    for variable, named in set_names:
        if _holds(present_env_value(settings_env(), variable), place[named:], error["input"]):
            return variable, named
    return set_names[0]


def _delimited_names(
    info: SettingsClassInfo, own: SettingsFieldInfo, place: tuple[int | str, ...]
) -> Iterator[tuple[str, int]]:
    """Each delimited name of ``own`` the env sets on the way to ``place``, the longest first, with its steps' count."""
    delimiter = _settings_class_of(info).model_config.get("env_nested_delimiter")
    if not delimiter:
        return
    for named in range(len(place), 0, -1):
        steps = delimiter.join(map(str, place[:named]))
        for name in own.accepted_env_vars:
            variable = fold_env_name(f"{name}{delimiter}{steps}")
            if present_env_value(settings_env(), variable) is not None:
                yield variable, named


def _holds(raw: str | None, steps: tuple[int | str, ...], refused: Any) -> bool:
    """Whether the env value ``raw`` holds the value ``refused`` at ``steps`` inside it, as text or as JSON."""
    if raw is None:
        return False
    if not steps and raw == refused:
        return True
    try:
        held = json.loads(raw)
    except ValueError:  # text that is no JSON holds nothing but itself
        return False
    for step in steps:
        if not isinstance(held, dict) or step not in held:
            return False
        held = held[step]
    return held == refused


def _field_rule(info: SettingsClassInfo, refused: SettingsFieldInfo, error: ErrorDetails, named: int) -> str:
    """The rule ``error`` names, after the path to it below the ``named`` steps its env var names."""
    steps = (refused.name, *error["loc"][1:])
    cls = _settings_class_of(info)
    path = _declared_path(cls, steps).removeprefix(_declared_path(cls, steps[: named + 1])).removeprefix(".")
    if refused.secret or refused.nested_group is not None:
        rule = f"the value is refused ({error['type']})"
        return f"{path}: {rule}" if path else rule
    return _refusal(path, error)


def _undecoded_refusal(
    info: SettingsClassInfo, groups: Mapping[str, SettingsClassInfo], exc: SettingsError
) -> SettingValueRefusal:
    """The refusal of a value the settings layer could not decode, of ``info`` or of a group nested in it.

    The error quotes the field's name alone, which both can hold; the text that failed tells them apart.
    """
    undecoded = exc.__cause__.doc if isinstance(exc.__cause__, JSONDecodeError) else None
    for own in _own_and_nested_fields(info, groups) if undecoded is not None else ():
        variable = _variable(own)
        if f'"{own.name}"' in str(exc) and present_env_value(settings_env(), variable) == undecoded:
            return SettingValueRefusal(_settings_class_of(info), variable, f"{variable}: not valid JSON")
    return SettingValueRefusal(_settings_class_of(info), None, f"{info.name}: {exc}")


def _own_and_nested_fields(
    info: SettingsClassInfo, groups: Mapping[str, SettingsClassInfo]
) -> Iterator[SettingsFieldInfo]:
    """The fields of ``info``, then those of the groups nested in it at any depth, each group once."""
    walked = [info]
    for group in walked:
        yield from group.fields
        for own in group.fields:
            nested = groups.get(own.nested_group) if own.nested_group is not None else None
            if nested is not None and nested not in walked:
                walked.append(nested)


def _is_loaded(info: SettingsClassInfo) -> bool:
    """Whether the group's module is loaded and holds the group's class under its name.

    A class defined inside a function has no name in its module: its module being loaded is enough.
    """
    module = sys.modules.get(info.module)
    path = info.qualname.removeprefix(f"{info.module}.")
    if module is None or "<locals>" in path:
        return module is not None
    try:
        return operator.attrgetter(path)(module) is _settings_class_of(info)
    except AttributeError:
        return False


def _variable(own: SettingsFieldInfo) -> str:
    """The env var the value of ``own`` is read from now; its first accepted name when the env sets none."""
    names = [*own.accepted_env_vars, *([own.default_namespace_var] if own.default_namespace_var else [])]
    return next((name for name in names if present_env_value(settings_env(), name) is not None), names[0])
