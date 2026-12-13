"""A template's stored folders: its ``skills`` and each ``StoredFolder`` in what its kind's schema validated.

A ``kind_settings`` is stored as its schema's dump (``mode="json", by_alias=True``); each folder's
place is the one that dump gives it, read from the validated value by the dump's own keys.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from itertools import chain
from typing import Any

from pydantic import BaseModel, RootModel
from pydantic.fields import ComputedFieldInfo, FieldInfo
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

#: A place in the stored ``kind_settings``: each step a member's key or a list item's index as the dump writes it.
type _Place = tuple[str | int, ...]


class UnmirroredDumpError(RuntimeError):
    """The schema's dump does not hold, at a place, what the schema validated there: its own serializer reshaped it."""

    def __init__(self, place: _Place, detail: str) -> None:
        """Name the place in the stored ``kind_settings`` and what the dump holds there instead."""
        super().__init__(f"its schema's dump does not mirror what it validated at {_place_text(place)}: {detail}")


@dataclass(frozen=True, slots=True)
class TemplateFolder:
    """One stored folder of a template: how a refusal names it, the body member it is in, and its stored mapping.

    ``stored`` is the folder's own mapping in the stored ``kind_settings``, where a save pins
    ``files``; ``None`` for a skill.
    """

    label: str
    field: str
    folder: StoredFolder
    stored: dict[str, Any] | None


def _skill_folders(body: AgentTemplateBody) -> Iterator[TemplateFolder]:
    for skill in body.skills:
        yield TemplateFolder(label=f"skill {skill.name}", field="skills", folder=skill, stored=None)


@dataclass(frozen=True, slots=True)
class _Gap:
    """Where the dump stopped mirroring the validated value, and how: loud only where a folder meets it."""

    place: _Place
    detail: str


def _dumped_key(name: str, info: FieldInfo | ComputedFieldInfo | None) -> str:
    """The key a ``by_alias`` dump writes the member ``name`` under, where it writes it."""
    if isinstance(info, FieldInfo):
        return info.serialization_alias or name
    if isinstance(info, ComputedFieldInfo):
        return info.alias or name
    return name


def _dumped_size(dumped: object, shape: type[dict[Any, Any]] | type[list[Any]]) -> str:
    """How many members ``dumped`` holds where it has ``shape``; its type's name where it has another."""
    return str(len(dumped)) if isinstance(dumped, shape) else type(dumped).__name__


def _dumped_fields(
    named: Iterable[tuple[str, FieldInfo | ComputedFieldInfo | None, object]], dumped: object, place: _Place
) -> Iterator[tuple[str | int, object, Any]]:
    """Each named field's value and its node in ``dumped`` under the key the dump writes it at, or the gap there."""
    for name, info, member in named:
        key = _dumped_key(name, info)
        if isinstance(dumped, _Gap):
            yield key, member, dumped
        elif not isinstance(dumped, dict):
            yield key, member, _Gap(place, "no mapping there")
        elif key in dumped:
            yield key, member, dumped[key]
        else:
            yield key, member, _Gap(place, f"no member {key}")


def _gapped(members: Iterable[object], gap: _Gap) -> Iterator[tuple[str | int, object, _Gap]]:
    """Each of ``members`` by its index, every one under ``gap``."""
    for index, member in enumerate(members):
        yield index, member, gap


def _members(value: object, dumped: object, place: _Place) -> Iterator[tuple[str | int, object, Any]]:
    """Each member of ``value``, its key or index and its node in ``dumped``, its dump at ``place``, or the gap."""
    if isinstance(value, BaseModel):
        model = type(value)
        named = ((name, info, getattr(value, name)) for name, info in model.model_fields.items())
        computed = ((name, info, getattr(value, name)) for name, info in model.model_computed_fields.items())
        extras = ((name, None, member) for name, member in (value.model_extra or {}).items())
        yield from _dumped_fields(chain(named, computed, extras), dumped, place)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        infos: Mapping[str, FieldInfo] = getattr(type(value), "__pydantic_fields__", {})
        named = ((each.name, infos.get(each.name), getattr(value, each.name)) for each in dataclasses.fields(value))
        yield from _dumped_fields(named, dumped, place)
    elif isinstance(value, Mapping):
        if isinstance(dumped, dict) and len(dumped) == len(value):
            for member, (key, dumped_member) in zip(value.values(), dumped.items(), strict=True):
                yield key, member, dumped_member
        else:
            size = f"{len(value)} members validated, {_dumped_size(dumped, dict)} dumped"
            yield from _gapped(value.values(), dumped if isinstance(dumped, _Gap) else _Gap(place, size))
    elif isinstance(value, Sequence | AbstractSet) and not isinstance(value, str | bytes | bytearray):
        if isinstance(dumped, list) and len(dumped) == len(value):
            for index, (member, dumped_member) in enumerate(zip(value, dumped, strict=True)):
                yield index, member, dumped_member
        else:
            size = f"{len(value)} members validated, {_dumped_size(dumped, list)} dumped"
            yield from _gapped(value, dumped if isinstance(dumped, _Gap) else _Gap(place, size))


def _found(value: object, dumped: object, place: _Place = ()) -> Iterator[tuple[_Place, StoredFolder, dict[str, Any]]]:
    """Each ``StoredFolder`` ``value`` holds, with its place and its own mapping in ``dumped``, ``value``'s dump."""
    if isinstance(value, StoredFolder):
        if isinstance(dumped, _Gap):
            raise UnmirroredDumpError(dumped.place, dumped.detail)
        if not isinstance(dumped, dict) or (dumped.get("name"), dumped.get("source")) != (value.name, value.source):
            raise UnmirroredDumpError(place, f"no folder {value.name} from {value.source} there")
        yield place, value, dumped
    elif isinstance(value, RootModel):
        yield from _found(value.root, dumped, place)
    else:
        for key, member, dumped_member in _members(value, dumped, place):
            yield from _found(member, dumped_member, (*place, key))


def _place_text(place: _Place) -> str:
    """``kind_settings`` and the place's members by name joined by ``.``, a list item as ``[<i>]``."""
    text = "kind_settings"
    for step in place:
        text += f"[{step}]" if isinstance(step, int) else f".{step}"
    return text


def kind_settings_folders(
    schema: type[BaseModel], kind_settings: dict[str, Any]
) -> tuple[dict[str, Any], list[TemplateFolder]]:
    """``kind_settings`` as ``schema`` validated and dumped it, and each folder the validated value holds, at its place.

    A ``kind_settings`` the schema refuses raises its ``ValidationError``; a dump that is no mapping,
    or does not hold a folder the schema validated at its place, raises :class:`UnmirroredDumpError`.
    """
    validated = schema.model_validate(kind_settings)
    settings: object = validated.model_dump(mode="json", by_alias=True)
    if not isinstance(settings, dict):
        raise UnmirroredDumpError((), "no mapping there")
    folders = [
        TemplateFolder(label=_place_text(place), field="kind_settings", folder=folder, stored=stored)
        for place, folder, stored in _found(validated, settings)
    ]
    return settings, folders


def template_folders(body: AgentTemplateBody, settings_folders: list[TemplateFolder]) -> list[TemplateFolder]:
    """Every stored folder of ``body``: its skills, then ``settings_folders``, those of its ``kind_settings``."""
    return [*_skill_folders(body), *settings_folders]


__all__ = ["TemplateFolder", "UnmirroredDumpError", "kind_settings_folders", "template_folders"]
