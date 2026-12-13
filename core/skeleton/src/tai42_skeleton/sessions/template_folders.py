"""A template's stored folders: every ``StoredFolder`` its body holds, with the noun its refusals name it by."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tai42_contract.sessions import AgentTemplateBody, StoredFolder

#: The template members that hold stored folders, each with the noun its refusals name a folder by.
STORED_FOLDER_FIELDS: Final = (("skills", "skill"), ("kind_folders", "kind folder"))


@dataclass(frozen=True, slots=True)
class TemplateFolder:
    """One stored folder of a template: the noun a refusal names it by, the body member it is in, and the folder."""

    noun: str
    field: str
    folder: StoredFolder

    @property
    def label(self) -> str:
        """How a refusal names the folder: its noun and its name."""
        return f"{self.noun} {self.folder.name}"


def template_folders(body: AgentTemplateBody) -> list[TemplateFolder]:
    """Every stored folder of ``body``, field by field in the order the model declares them."""
    return [
        TemplateFolder(noun=noun, field=field, folder=folder)
        for field, noun in STORED_FOLDER_FIELDS
        for folder in getattr(body, field)
    ]


__all__ = ["STORED_FOLDER_FIELDS", "TemplateFolder", "template_folders"]
