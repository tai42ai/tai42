"""A template's stored folders: its ``skills`` and each ``StoredFolder`` its kind's schema serialized.

A ``kind_settings`` is stored as its schema's dump (``mode="json", by_alias=True``); each folder
the dump serialized stamps its own mapping there, and its place is where the stamp is.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from tai42_contract.sessions import (
    STORED_FOLDER_ORDINAL_KEY,
    AgentTemplateBody,
    StoredFolder,
    collected_stored_folders,
)

#: A place in the stored ``kind_settings``: each step a member's key or a list item's index as the dump writes it.
type _Place = tuple[str | int, ...]


class UnstoredFolderError(RuntimeError):
    """The schema's dump does not store each folder it serialized as one mapping of its own in an object."""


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


def _stamped(node: object, place: _Place = ()) -> Iterator[tuple[_Place, dict[str, Any]]]:
    """Each mapping in the JSON ``node`` that carries a folder's ordinal stamp, with its place."""
    if isinstance(node, dict):
        if STORED_FOLDER_ORDINAL_KEY in node:
            yield place, node
        for key, member in node.items():
            yield from _stamped(member, (*place, key))
    elif isinstance(node, list):
        for index, member in enumerate(node):
            yield from _stamped(member, (*place, index))


def _place_text(place: _Place) -> str:
    """``kind_settings`` and the place's members by name joined by ``.``, a list item as ``[<i>]``."""
    text = "kind_settings"
    for step in place:
        text += f"[{step}]" if isinstance(step, int) else f".{step}"
    return text


def _unstamped(settings: dict[str, Any], found: list[StoredFolder]) -> list[tuple[_Place, dict[str, Any]]]:
    """Each of ``found``'s place and mapping in ``settings``, by its ordinal, each stamp removed."""
    placed: dict[int, tuple[_Place, dict[str, Any]]] = {}
    for place, stored in _stamped(settings):
        ordinal = stored.pop(STORED_FOLDER_ORDINAL_KEY)
        if ordinal in placed:
            first = _place_text(placed[ordinal][0])
            raise UnstoredFolderError(f"its schema's dump writes the folder at {first} again at {_place_text(place)}")
        placed[ordinal] = (place, stored)
    for ordinal, folder in enumerate(found):
        if ordinal not in placed:
            raise UnstoredFolderError(
                f"its schema's dump does not carry the folder {folder.name} from {folder.source} it serialized"
            )
    return [placed[ordinal] for ordinal in range(len(found))]


def kind_settings_folders(
    schema: type[BaseModel], kind_settings: dict[str, Any]
) -> tuple[dict[str, Any], list[TemplateFolder]]:
    """``kind_settings`` as ``schema`` validated and dumped it, and each folder the dump serialized, at its place.

    A ``kind_settings`` the schema refuses raises its ``ValidationError``; a dump that is no object,
    writes a folder twice, or does not carry a folder it serialized raises
    :class:`UnstoredFolderError`.
    """
    validated = schema.model_validate(kind_settings)
    with collected_stored_folders() as found:
        settings: object = validated.model_dump(mode="json", by_alias=True)
    if not isinstance(settings, dict):
        raise UnstoredFolderError(f"its schema's dump is {type(settings).__name__}, not an object")
    folders = [
        TemplateFolder(label=_place_text(place), field="kind_settings", folder=folder, stored=stored)
        for folder, (place, stored) in zip(found, _unstamped(settings, found), strict=True)
    ]
    return settings, folders


def template_folders(body: AgentTemplateBody, settings_folders: list[TemplateFolder]) -> list[TemplateFolder]:
    """Every stored folder of ``body``: its skills, then ``settings_folders``, those of its ``kind_settings``."""
    return [*_skill_folders(body), *settings_folders]


__all__ = ["TemplateFolder", "UnstoredFolderError", "kind_settings_folders", "template_folders"]
