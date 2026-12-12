"""A template's stored folders: its ``skills``, and each ``StoredFolder`` its kind's schema found in ``kind_settings``.

A folder in ``kind_settings`` is found in the value the kind's schema validated, at the members
the body carried: a model's field as the body named it, a mapping's key, a list's item. A
schema's default is no folder the body named.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from pydantic.fields import FieldInfo
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

#: A place in ``kind_settings``: each step a member's key or a list item's index.
type SettingsPlace = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class TemplateFolder:
    """One stored folder of a template: how a refusal names it, the body member it is in, and its place there.

    ``place`` is the folder's place in ``kind_settings``; ``None`` for a skill.
    """

    label: str
    field: str
    folder: StoredFolder
    place: SettingsPlace | None


def _skill_folders(body: AgentTemplateBody) -> Iterator[TemplateFolder]:
    for skill in body.skills:
        yield TemplateFolder(label=f"skill {skill.name}", field="skills", folder=skill, place=None)


def _carried_key(raw: Mapping[str, Any], name: str, info: FieldInfo) -> str:
    """The key of ``raw`` the field ``name`` was validated from: its alias where the body used it, else its name."""
    for key in (info.validation_alias, info.alias):
        if isinstance(key, str) and key in raw:
            return key
    return name


def _found(value: object, raw: object, place: SettingsPlace) -> Iterator[tuple[SettingsPlace, StoredFolder]]:
    if isinstance(value, StoredFolder):
        yield place, value
    elif isinstance(value, BaseModel) and isinstance(raw, Mapping):
        fields = type(value).model_fields
        for name in [name for name in fields if name in value.model_fields_set]:
            key = _carried_key(raw, name, fields[name])
            yield from _found(getattr(value, name), raw[key], (*place, key))
    elif isinstance(value, Mapping) and isinstance(raw, Mapping):
        for key, item in value.items():
            yield from _found(item, raw[key], (*place, key))
    elif isinstance(value, Sequence) and not isinstance(value, str) and isinstance(raw, Sequence):
        for index, (item, raw_item) in enumerate(zip(value, raw, strict=True)):
            yield from _found(item, raw_item, (*place, index))


def _place_text(place: SettingsPlace) -> str:
    """``kind_settings`` and the place's members by name joined by ``.``, a list item as ``[<i>]``."""
    text = "kind_settings"
    for step in place:
        text += f"[{step}]" if isinstance(step, int) else f".{step}"
    return text


def template_folders(body: AgentTemplateBody, kind_settings: BaseModel) -> list[TemplateFolder]:
    """Every stored folder of ``body``: its skills, then those of ``kind_settings``, its kind's validation of them."""
    settings = [
        TemplateFolder(label=_place_text(place), field="kind_settings", folder=folder, place=place)
        for place, folder in _found(kind_settings, body.kind_settings, ())
    ]
    return [*_skill_folders(body), *settings]


__all__ = ["SettingsPlace", "TemplateFolder", "template_folders"]
