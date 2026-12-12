"""A template's stored folders: its ``skills`` and each ``StoredFolder`` its kind's schema built from ``kind_settings``.

A folder in ``kind_settings`` is found at the member of the body the schema built it from, whatever
the schema's shape: the validation reports each folder beside its input, and the body is searched
for that input. A folder the schema built from no member of the body, a default, is none the body
named.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from tai42_contract.sessions import STORED_FOLDERS_BUILT_KEY, AgentTemplateBody, StoredFolder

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


def _placed(
    raw: object, built: Mapping[int, StoredFolder], place: SettingsPlace
) -> Iterator[tuple[SettingsPlace, StoredFolder]]:
    """Each folder of ``built`` (keyed by its input's ``id``) whose input is a member of ``raw``, at its place."""
    if isinstance(raw, Mapping):
        folder = built.get(id(raw))
        if folder is not None:
            yield place, folder
            return
        for key, item in raw.items():
            yield from _placed(item, built, (*place, key))
    elif isinstance(raw, list | tuple):
        for index, item in enumerate(raw):
            yield from _placed(item, built, (*place, index))


def _place_text(place: SettingsPlace) -> str:
    """``kind_settings`` and the place's members by name joined by ``.``, a list item as ``[<i>]``."""
    text = "kind_settings"
    for step in place:
        text += f"[{step}]" if isinstance(step, int) else f".{step}"
    return text


def kind_settings_folders(schema: type[BaseModel], kind_settings: dict[str, Any]) -> list[TemplateFolder]:
    """Each folder ``schema`` builds from a member of ``kind_settings``, at that member's place, in the body's order.

    A ``kind_settings`` the schema refuses raises its ``ValidationError``.
    """
    built: list[tuple[object, StoredFolder]] = []
    schema.model_validate(kind_settings, context={STORED_FOLDERS_BUILT_KEY: built})
    by_input = {id(value): folder for value, folder in built}
    return [
        TemplateFolder(label=_place_text(place), field="kind_settings", folder=folder, place=place)
        for place, folder in _placed(kind_settings, by_input, ())
    ]


def template_folders(body: AgentTemplateBody, settings_folders: list[TemplateFolder]) -> list[TemplateFolder]:
    """Every stored folder of ``body``: its skills, then ``settings_folders``, those of its ``kind_settings``."""
    return [*_skill_folders(body), *settings_folders]


__all__ = ["SettingsPlace", "TemplateFolder", "kind_settings_folders", "template_folders"]
