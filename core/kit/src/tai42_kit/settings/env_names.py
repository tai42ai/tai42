"""Which settings fields an env name sets, as the settings layer reads env names.

An :class:`EnvNameIndex` is built from env-reader descriptions
(:class:`~tai42_kit.settings.EnvReader`). A field is set by more names than its accepted env
names:

* a nested group's JSON name — the accepted name of the field that references it, e.g.
  ``HOOKS_REDIS`` — sets every field of that group, and of the groups it nests in turn;
* in a reader that declares an ``env_nested_delimiter``, a delimited name — an accepted name of
  one of its fields, the delimiter, then the path below it, e.g.
  ``TAI_RATE_LIMIT_REDIS__REDIS_URL`` — sets the field the path names: a field of a nested
  group, or a field whose value is an object or an array, under any path below it.

Every name is compared folded (:func:`~tai42_kit.settings.fold_env_name`), as the settings
layer reads env names. The fields are the scalar fields: a nested-group reference is not one;
the fields of the group it references are. A ``TAI_DEFAULT_*`` fallback is not a name of the
field it falls back for. Two descriptions of one reader (two versions of a group) count as one
reader that sets, under a name, every field either sets.

:func:`settings_fields_set_by` and :func:`settings_field_env_value` answer over the settings
groups registered at the call, through the index of their descriptions; it is rebuilt whenever
the registrations change.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from pydantic_settings import BaseSettings, EnvSettingsSource
from pydantic_settings.sources.utils import parse_env_vars

from tai42_kit.settings.field_values import fold_env_name, present_env_value
from tai42_kit.settings.reader_descriptions import EnvReader
from tai42_kit.settings.registry import (
    _REGISTRY,
    SettingsClassInfo,
    SettingsFieldInfo,
    _registered_infos,
    _registered_readers,
    _settings_class_of,
)

# The JSON-schema types whose values pydantic-settings reads as complex (decoded from JSON,
# and filled from delimited names below the field).
_COMPLEX_TYPES = frozenset({"object", "array"})


class SettingsFieldRef(NamedTuple):
    """One scalar settings field: its reader's qualified name and the field's name."""

    group: str
    field: str


@dataclass(frozen=True)
class _Field:
    """One field of a reader, over every description of the reader the index holds."""

    name: str
    env_names: tuple[str, ...]
    aliases: tuple[str, ...]
    # The nested readers the field holds, among the readers the index holds.
    children: tuple[str, ...]
    # Whether a description reads the field as a value of its own (not a nested group).
    scalar: bool


@dataclass(frozen=True)
class _Link:
    """A nested-group reference: field ``field`` of ``parent`` holds the group ``child``."""

    parent: str
    field: str
    child: str


@dataclass(frozen=True)
class _Delimited:
    """The delimited names below one accepted name of a field of a reader with a nested delimiter."""

    # ``prefix`` is the accepted name and the delimiter, folded; ``delimiter`` is as the reader declares it.
    prefix: str
    delimiter: str
    maxsplit: int
    group: str
    field: str
    # The group a nested-group reference holds; ``None`` for a complex scalar field.
    child: str | None


def _unique(names: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(names))


def _merged_groups(readers: list[EnvReader]) -> dict[str, dict[str, _Field]]:
    """Each reader's fields, the descriptions of one qualified name merged field by field."""
    held = {reader.qualname for reader in readers}
    parts: dict[str, dict[str, list[Any]]] = {}
    for reader in readers:
        group = parts.setdefault(reader.qualname, {})
        for field in reader.fields:
            env_names, aliases, children, scalar = group.setdefault(field.name, [[], [], [], [False]])
            env_names.extend(field.env_names)
            aliases.extend(field.aliases)
            if field.nested is None:
                scalar[0] = True
            elif field.nested in held:
                children.append(field.nested)
    return {
        qualname: {
            name: _Field(name, _unique(env_names), _unique(aliases), _unique(children), scalar[0])
            for name, (env_names, aliases, children, scalar) in fields.items()
        }
        for qualname, fields in parts.items()
    }


def _links_of(groups: Mapping[str, Mapping[str, _Field]]) -> dict[str, tuple[_Link, ...]]:
    """Every parent field that holds each nested group, by the nested group's qualified name."""
    links: dict[str, list[_Link]] = {}
    for qualname, fields in groups.items():
        for field in fields.values():
            for child in field.children:
                links.setdefault(child, []).append(_Link(parent=qualname, field=field.name, child=child))
    return {child: tuple(found) for child, found in links.items()}


def _delimited_rules(readers: list[EnvReader], groups: Mapping[str, Mapping[str, _Field]]) -> tuple[_Delimited, ...]:
    """The delimited-name rules of every reader that reads nested names, each rule once.

    A field takes delimited names when it holds a nested group among ``groups`` or is a complex
    (object or array) field of its own.
    """
    delimited: dict[_Delimited, None] = {}
    for reader in readers:
        if not reader.nested_delimiter:
            continue
        for field in reader.fields:
            child = field.nested if field.nested in groups else None
            if child is None and (field.nested is not None or not field.complex):
                continue
            for name in field.env_names:
                rule = _Delimited(
                    prefix=fold_env_name(name + reader.nested_delimiter),
                    delimiter=reader.nested_delimiter,
                    maxsplit=(reader.nested_max_split or 0) - 1,
                    group=reader.qualname,
                    field=field.name,
                    child=child,
                )
                delimited[rule] = None
    return tuple(delimited)


class EnvNameIndex:
    """The env names a set of env readers reads, resolved to the scalar fields they set.

    Built with :meth:`of`; immutable.
    """

    def __init__(
        self,
        groups: Mapping[str, Mapping[str, _Field]],
        exact: Mapping[str, frozenset[SettingsFieldRef]],
        delimited: tuple[_Delimited, ...],
        links: Mapping[str, tuple[_Link, ...]],
    ) -> None:
        """Hold the merged groups, the exact names, the delimited rules and the parent links; see :meth:`of`."""
        self._groups = groups
        self._exact = exact
        self._delimited = delimited
        self._links = links

    @classmethod
    def of(cls, readers: Iterable[EnvReader]) -> EnvNameIndex:
        """The index of ``readers``; a nested reader that is not among them sets nothing."""
        readers = list(readers)
        groups = _merged_groups(readers)
        links = _links_of(groups)
        structure = cls(groups, {}, (), links)
        return cls(groups, structure._exact_names(), _delimited_rules(readers, groups), links)

    def _exact_names(self) -> dict[str, frozenset[SettingsFieldRef]]:
        """Every folded env name of every field, mapped to the scalar fields it sets."""
        exact: dict[str, set[SettingsFieldRef]] = {}
        for qualname, fields in self._groups.items():
            for field in fields.values():
                reached = self._field_leaves(qualname, field, frozenset())
                for name in field.env_names:
                    exact.setdefault(fold_env_name(name), set()).update(reached)
        return {name: frozenset(refs) for name, refs in exact.items()}

    def _field_leaves(self, group: str, field: _Field, seen: frozenset[str]) -> frozenset[SettingsFieldRef]:
        """The scalar fields ``field`` of ``group`` sets: itself, or every field of the groups it holds."""
        found: set[SettingsFieldRef] = {SettingsFieldRef(group, field.name)} if field.scalar else set()
        for child in field.children:
            found |= self._leaves(child, seen | {group})
        return frozenset(found)

    def _leaves(self, group: str, seen: frozenset[str]) -> frozenset[SettingsFieldRef]:
        """Every scalar field of ``group`` and of the groups it nests, a group already on the way skipped."""
        if group in seen:
            return frozenset()
        found: set[SettingsFieldRef] = set()
        for field in self._groups[group].values():
            found |= self._field_leaves(group, field, seen)
        return frozenset(found)

    def _sub_field(self, group: str, segment: str) -> _Field | None:
        """The field of ``group`` a path segment names: by its field name or a name its alias declares, folded."""
        for field in self._groups[group].values():
            if segment in {fold_env_name(field.name), *(fold_env_name(alias) for alias in field.aliases)}:
                return field
        return None

    def _below(self, group: str, segments: list[str], seen: frozenset[str]) -> frozenset[SettingsFieldRef]:
        """The scalar fields a path of segments below a nested group sets."""
        field = self._sub_field(group, segments[0])
        if field is None or group in seen:
            return frozenset()
        found: set[SettingsFieldRef] = {SettingsFieldRef(group, field.name)} if field.scalar else set()
        for child in field.children:
            if len(segments) == 1:
                found |= self._leaves(child, frozenset())
            else:
                found |= self._below(child, segments[1:], seen | {group})
        return frozenset(found)

    def fields_set_by(self, name: str) -> frozenset[SettingsFieldRef]:
        """Every scalar field of the index's readers the env name ``name`` can set; empty when it sets none."""
        folded = fold_env_name(name)
        found = set(self._exact.get(folded, frozenset()))
        for rule in self._delimited:
            if not folded.startswith(rule.prefix) or len(folded) == len(rule.prefix):
                continue
            if rule.child is None:
                found.add(SettingsFieldRef(rule.group, rule.field))
                continue
            segments = folded[len(rule.prefix) :].split(fold_env_name(rule.delimiter), rule.maxsplit)
            found |= self._below(rule.child, segments, frozenset())
        return frozenset(found)


# The registered groups' index and the registrations it was built from, compared by identity. The
# registrations are held, not their ids: a freed registration's id can be a later one's.
_cache: tuple[tuple[SettingsClassInfo, ...], EnvNameIndex] | None = None


def _index() -> EnvNameIndex:
    global _cache
    infos = tuple(_registered_infos())
    if _cache is None or tuple(map(id, _cache[0])) != tuple(map(id, infos)):
        _cache = (infos, EnvNameIndex.of(_registered_readers()))
    return _cache[1]


def settings_fields_set_by(name: str) -> frozenset[SettingsFieldRef]:
    """Every registered scalar settings field the env name ``name`` can set; empty when it sets none."""
    return _index().fields_set_by(name)


_MISSING = object()


def _merged(low: Any, high: Any) -> Any:
    """``high`` over ``low`` as the settings layer combines its sources: objects merge key by key, deeply."""
    if isinstance(low, dict) and isinstance(high, dict):
        out = dict(low)
        for key, value in high.items():
            out[key] = _merged(out[key], value) if key in out else value
        return out
    return high


def _reader_class(group: str) -> type[BaseSettings]:
    """The class of a registered settings group."""
    return _settings_class_of(_REGISTRY[group])


def _read(env: Mapping[str, str], group: str, field: str) -> Any:
    """What ``env`` gives the field ``field`` of ``group`` through its own names, decoded, or ``_MISSING``.

    The settings layer's own env source reads it: the value of the first name set, with the
    delimited names below it merged over an object or over no value.
    """
    cls = _reader_class(group)
    info = cls.model_fields[field]
    source = EnvSettingsSource(cls)
    source.env_vars = parse_env_vars(env, source.case_sensitive, source.env_ignore_empty, source.env_parse_none_str)
    raw, _key, is_complex = source.get_field_value(info, field)
    try:
        value = source.prepare_field_value(field, info, raw, is_complex)
    except ValueError as exc:
        raise ValueError(
            f"one of the env vars {', '.join(env)} is not valid JSON for the settings field it sets"
        ) from exc
    return _MISSING if value is None else value


def _parent_layers(
    index: EnvNameIndex, env: Mapping[str, str], path: list[SettingsFieldRef], seen: frozenset[str]
) -> list[Any]:
    """The values the groups that nest ``path[0].group`` give the field ``path`` ends at, lowest precedence first.

    ``env`` holds the names that set the field. A parent passes the nested group its JSON name's
    value with its delimited names merged over it, and that beats the nested group's own env
    names; the parent's own parents beat it in turn. When the group is nested by more than one
    group, the first one that gives a value is read.
    """
    group = path[0].group
    if group in seen:
        return []
    for link in index._links.get(group, ()):
        given = _read(env, link.parent, link.field)
        layer = _MISSING if given is _MISSING else _json_member(index, given, link.parent, path)
        outer = _parent_layers(index, env, [SettingsFieldRef(link.parent, link.field), *path], seen | {group})
        layers = ([] if layer is _MISSING else [layer]) + outer
        if layers:
            return layers
    return []


def _json_member(index: EnvNameIndex, value: Any, holder: str, path: list[SettingsFieldRef]) -> Any:
    """The member of a decoded JSON value of a field of ``holder`` ``path`` names, or ``_MISSING``.

    Each step goes by an alias, in the order declared, or by the field's name. A key is matched
    without case unless both the group that holds the value and the group it is given to read
    names case-sensitively; of two keys that differ only by case the last is read.
    """
    for ref in path:
        if not isinstance(value, dict):
            return _MISSING
        exact = all(_reader_class(group).model_config.get("case_sensitive") for group in (holder, ref.group))
        members = value if exact else {fold_env_name(key): member for key, member in value.items()}
        for name in (*index._groups[ref.group][ref.field].aliases, ref.field):
            key = name if exact else fold_env_name(name)
            if key in members:
                value = members[key]
                break
        else:
            return _MISSING
        holder = ref.group
    return value


def settings_field_env_value(env: Mapping[str, str], group: str, field: SettingsFieldInfo) -> str | None:
    """The value ``env`` gives the scalar field ``field`` of the settings group ``group``; ``None`` when none.

    ``group`` is the group's qualified name. Read as the settings layer reads it. In precedence
    order, highest first: the registered groups that nest ``group`` (outermost first), each
    through its JSON name with its delimited names merged over it; then the field's own names, an
    object or array field's delimited names merged over them. Objects from several of these merge
    key by key, as the settings layer combines them. Empty values are absent. The value is in env
    form: a string read from one name as it is, anything else JSON-encoded. A name whose value
    must be JSON to be merged or to hold the field, and is not, raises, and so does a nested-group
    reference, which holds no value of its own.
    """
    if field.nested_group is not None:
        raise ValueError(f"settings field {group}.{field.name} references a nested group; it holds no value of its own")
    own = next((raw for name in field.accepted_env_vars if (raw := present_env_value(env, name)) is not None), None)
    index = _index()
    ref = SettingsFieldRef(group, field.name)
    accepted = {fold_env_name(name) for name in field.accepted_env_vars}
    setting = {name: value for name, value in env.items() if value != "" and ref in index.fields_set_by(name)}
    if all(fold_env_name(name) in accepted for name in setting):
        return own
    value: Any = _read(setting, group, field.name) if field.type in _COMPLEX_TYPES else own
    layers = [] if value is None or value is _MISSING else [value]
    layers += _parent_layers(index, setting, [ref], frozenset())
    if not layers:
        return None
    value = layers[0]
    for layer in layers[1:]:
        value = _merged(value, layer)
    return value if isinstance(value, str) else json.dumps(value)
