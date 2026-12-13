"""A template's stored folders: its ``skills`` and each ``StoredFolder`` in what its kind's schema validated.

A ``kind_settings`` is stored as its schema's dump (``mode="json", by_alias=True``); each folder's
place is the one that dump gives it, read from the validated value by the dump's own keys.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, RootModel
from pydantic.fields import FieldInfo
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

#: A place in ``kind_settings``: each step a member's key or a list item's index.
type SettingsPlace = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class TemplateFolder:
    """One stored folder of a template: how a refusal names it, the body member it is in, and its place there.

    ``place`` is the folder's place in the stored ``kind_settings``; ``None`` for a skill.
    """

    label: str
    field: str
    folder: StoredFolder
    place: SettingsPlace | None


def _skill_folders(body: AgentTemplateBody) -> Iterator[TemplateFolder]:
    for skill in body.skills:
        yield TemplateFolder(label=f"skill {skill.name}", field="skills", folder=skill, place=None)


def _dumped_key(name: str, info: FieldInfo | None) -> str | None:
    """The key a ``by_alias`` dump writes the field ``name`` under; ``None`` for a field it leaves out."""
    if info is None:
        return name
    if info.exclude:
        return None
    return info.serialization_alias or name


def _members(value: object) -> Iterator[tuple[str | int, object]]:
    """Each member of ``value`` under the key or index its dump gives it."""
    if isinstance(value, BaseModel):
        for name, info in type(value).model_fields.items():
            key = _dumped_key(name, info)
            if key is not None:
                yield key, getattr(value, name)
        yield from (value.model_extra or {}).items()
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        infos: Mapping[str, FieldInfo] = getattr(type(value), "__pydantic_fields__", {})
        for each in dataclasses.fields(value):
            key = _dumped_key(each.name, infos.get(each.name))
            if key is not None:
                yield key, getattr(value, each.name)
    elif isinstance(value, Mapping):
        for key, member in value.items():
            yield str(key), member
    elif isinstance(value, Sequence | AbstractSet) and not isinstance(value, str | bytes | bytearray):
        yield from enumerate(value)


def _found(value: object, place: SettingsPlace = ()) -> Iterator[tuple[SettingsPlace, StoredFolder]]:
    """Each ``StoredFolder`` ``value`` holds, at its place in ``value``'s ``mode="json", by_alias=True`` dump."""
    if isinstance(value, StoredFolder):
        yield place, value
    elif isinstance(value, RootModel):
        yield from _found(value.root, place)
    else:
        for key, member in _members(value):
            yield from _found(member, (*place, key))


def _place_text(place: SettingsPlace) -> str:
    """``kind_settings`` and the place's members by name joined by ``.``, a list item as ``[<i>]``."""
    text = "kind_settings"
    for step in place:
        text += f"[{step}]" if isinstance(step, int) else f".{step}"
    return text


def kind_settings_folders(
    schema: type[BaseModel], kind_settings: dict[str, Any]
) -> tuple[dict[str, Any], list[TemplateFolder]]:
    """``kind_settings`` as ``schema`` validated and dumped it, and each folder the validated value holds, at its place.

    A ``kind_settings`` the schema refuses raises its ``ValidationError``.
    """
    validated = schema.model_validate(kind_settings)
    settings = validated.model_dump(mode="json", by_alias=True)
    folders = [
        TemplateFolder(label=_place_text(place), field="kind_settings", folder=folder, place=place)
        for place, folder in _found(validated)
    ]
    return settings, folders


def template_folders(body: AgentTemplateBody, settings_folders: list[TemplateFolder]) -> list[TemplateFolder]:
    """Every stored folder of ``body``: its skills, then ``settings_folders``, those of its ``kind_settings``."""
    return [*_skill_folders(body), *settings_folders]


__all__ = ["SettingsPlace", "TemplateFolder", "kind_settings_folders", "template_folders"]
