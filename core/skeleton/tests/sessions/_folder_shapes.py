"""The shapes a kind's schema may give a stored folder, shared by the finder's tests and the save door's."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field, RootModel
from pydantic.dataclasses import dataclass
from tai42_contract.sessions import StoredFolder


class Nested(BaseModel):
    f: StoredFolder
    g: int


def copied_dict(value: object) -> object:
    return dict(value) if isinstance(value, dict) else value


def folder_from_text(value: object) -> object:
    """A ``"<name>:<source>"`` text as the folder it names; anything else as it is."""
    if isinstance(value, str):
        name, source = value.split(":")
        return {"name": name, "source": source}
    return value


@dataclass
class Held:
    folder: StoredFolder = Field(alias="the-folder")


class RootFolder(RootModel[StoredFolder]):
    pass


class SubFolder(StoredFolder):
    pass


class Role(Enum):
    LEAD = "lead"
