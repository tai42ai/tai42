"""A template's stored folders: every ``StoredFolder`` its body holds, with the noun its refusals name it by."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tai42_contract.sessions import AgentTemplateBody, StoredFolder

#: The template members that hold stored folders, each with the noun its refusals name a folder by and whether
#: a folder of it may name an installed skill by ``item``.
STORED_FOLDER_FIELDS: Final = (("skills", "skill", True), ("kind_folders", "kind folder", False))


@dataclass(frozen=True, slots=True)
class TemplateFolder:
    """One stored folder of a template: its refusals' noun, its body member, whether it may name an item, the folder."""

    noun: str
    field: str
    takes_item: bool
    folder: StoredFolder

    @property
    def label(self) -> str:
        """How a refusal names the folder: its noun and its name."""
        return f"{self.noun} {self.folder.name}"


def template_folders(body: AgentTemplateBody) -> list[TemplateFolder]:
    """Every stored folder of ``body``, field by field in the order the model declares them."""
    return [
        TemplateFolder(noun=noun, field=field, takes_item=takes_item, folder=folder)
        for field, noun, takes_item in STORED_FOLDER_FIELDS
        for folder in getattr(body, field)
    ]


__all__ = ["STORED_FOLDER_FIELDS", "TemplateFolder", "template_folders"]
