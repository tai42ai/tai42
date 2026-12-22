"""What the registered settings groups refuse of the process env, each refusal naming its env var and no secret.

Every registered group is built from the env as it is at the call, past the cached accessors, so a
caller that models an env in ``os.environ`` learns what a process started on it could not read.

A required setting the env leaves unset is no refusal: its feature is not configured, and says so
at use. A feature is so switched on and off one setting at a time.
"""

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from pydantic import ValidationError
from pydantic_core import ErrorDetails
from pydantic_settings import SettingsError

from tai42_kit.model_refusals import _declared_path, _refusal
from tai42_kit.settings.base import fold_env_name, present_env_value
from tai42_kit.settings.default_namespace import default_wins_unlogged
from tai42_kit.settings.registry import SettingsClassInfo, SettingsFieldInfo, _registered_infos, _settings_class_of


@dataclass(frozen=True)
class SettingValueRefusal:
    """One refusal: its text, and the refused value, which tells two refusals of one text apart and is never shown."""

    text: str
    value: str | None = field(default=None, repr=False)


def settings_value_refusals() -> frozenset[SettingValueRefusal]:
    """What the registered settings groups refuse of the env as it is now; empty when every group reads it.

    A refusal's text is one line, ``<env var>: <the rule>``, the env var the one the value was read
    from (a ``TAI_DEFAULT_*`` one where the setting fell back to it), or ``<group>: <the rule>``
    where a group refuses its settings together. An unset required setting has none. The rule is worded as
    :func:`~tai42_kit.model_refusals.refusals_text` words it; a secret setting's, and a nested
    group's read from its one JSON name, is the rule's name alone, since a validator's own text can
    quote the value.
    """
    infos = _registered_infos()
    groups = {info.name: info for info in infos}
    refusals: set[SettingValueRefusal] = set()
    with default_wins_unlogged():
        for info in infos:
            try:
                _settings_class_of(info)()
            except ValidationError as exc:
                # A nested group built as a field's default refuses under its own title.
                refused = info if exc.title == info.name else groups.get(exc.title, info)
                refusals.update(_model_refusals(refused, exc))
            except SettingsError as exc:
                refusals.add(_undecoded_refusal(info, exc))
            except Exception as exc:  # a group no process can build is refused, whatever its validator raised
                refusals.add(SettingValueRefusal(f"{info.name}: cannot be read ({type(exc).__name__})"))
    return frozenset(refusals)


def _model_refusals(info: SettingsClassInfo, exc: ValidationError) -> Iterator[SettingValueRefusal]:
    """The refusals ``exc`` makes of the group ``info``, an unset required setting left out."""
    fields = _fields_by_place(info)
    for error in exc.errors(include_url=False):
        loc = error["loc"]
        if error["type"] == "missing" and len(loc) == 1:
            continue
        refused = fields.get(fold_env_name(str(loc[0]))) if loc else None
        if refused is None:
            yield SettingValueRefusal(_refusal(info.name, error))
        else:
            text = f"{_variable(refused)}: {_field_rule(info, refused, error)}"
            yield SettingValueRefusal(text, value=repr(error["input"]))


def _fields_by_place(info: SettingsClassInfo) -> Mapping[str, SettingsFieldInfo]:
    """The group's fields by each name an error can place them at, folded: an accepted env name or the field name."""
    by_place = {fold_env_name(name): own for own in info.fields for name in own.accepted_env_vars}
    return by_place | {fold_env_name(own.name): own for own in info.fields}


def _field_rule(info: SettingsClassInfo, refused: SettingsFieldInfo, error: ErrorDetails) -> str:
    """The rule ``error`` names, after the path to it inside the value of ``refused``."""
    whole = _declared_path(_settings_class_of(info), (refused.name, *error["loc"][1:]))
    path = whole.partition(".")[2]
    if refused.secret or refused.nested_group is not None:
        rule = f"the value is refused ({error['type']})"
        return f"{path}: {rule}" if path else rule
    return _refusal(path, error)


def _undecoded_refusal(info: SettingsClassInfo, exc: SettingsError) -> SettingValueRefusal:
    """The refusal of a value the settings layer could not decode; its error quotes the field's name."""
    for own in info.fields:
        if f'"{own.name}"' in str(exc):
            variable = _variable(own)
            return SettingValueRefusal(f"{variable}: not valid JSON", value=present_env_value(os.environ, variable))
    return SettingValueRefusal(f"{info.name}: {exc}")


def _variable(own: SettingsFieldInfo) -> str:
    """The env var the value of ``own`` is read from now; its first accepted name when the env sets none."""
    names = [*own.accepted_env_vars, *([own.default_namespace_var] if own.default_namespace_var else [])]
    return next((name for name in names if present_env_value(os.environ, name) is not None), names[0])
