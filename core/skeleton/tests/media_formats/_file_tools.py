"""Base tools for the preset's place tests: a file marked on an argument, one marked inside an object, and none."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field
from pydantic.config import JsonDict
from tai42_contract.app import tai42_app

_MARKED: JsonDict = {"x-tai42-attachment": True}


class Folder(BaseModel):
    """A folder whose files are marked on the items of a list."""

    title: str
    files: list[Annotated[str, Field(json_schema_extra=_MARKED)]]


@tai42_app.tools.tool
def read_document(document: Annotated[str, Field(json_schema_extra=_MARKED)], tone: str = "plain") -> str:
    """Read one document."""
    return f"{tone}:{document}"


@tai42_app.tools.tool
def read_folder(folder: Folder) -> str:
    """Read the files of a folder."""
    return folder.title


@tai42_app.tools.tool
def say(text: str) -> str:
    """Say a text."""
    return text
