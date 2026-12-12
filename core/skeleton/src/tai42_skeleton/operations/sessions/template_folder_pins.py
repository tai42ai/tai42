"""The save's pin of a template's stored folders: each folder's files, listed once among those the saver may read.

A folder is the stored files whose id begins with ``<source>/``; the save lists that prefix and
keeps the ids the acting principal reads, so a version's files are fixed at its save.
"""

from __future__ import annotations

import copy
from collections.abc import MutableMapping
from typing import Any

from pydantic import BaseModel
from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import records_in_reach
from tai42_skeleton.sessions.template_folders import SettingsPlace, TemplateFolder, template_folders
from tai42_skeleton.storage.ownership import FILE_FEATURE, stored_file_ownership


async def _pinned(placed: TemplateFolder) -> StoredFolder:
    folder = placed.folder
    listed = await stored_file_ownership().read_under(f"{folder.source}/")
    files = [resource_id for resource_id, _ in await records_in_reach(listed, feature=FILE_FEATURE)]
    if not files:
        raise BadRequestError(f"{placed.label}: no stored file under {folder.source}", extra={"field": placed.field})
    return folder.model_copy(update={"files": files})


def _put(settings: MutableMapping[str, Any], place: SettingsPlace, folder: StoredFolder) -> None:
    *path, last = place
    container: Any = settings
    for step in path:
        container = container[step]
    container[last] = folder.model_dump(mode="json")


async def pinned_template(body: AgentTemplateBody, kind_settings: BaseModel) -> AgentTemplateBody:
    """``body`` with every stored folder's ``files`` pinned; ``kind_settings`` is ``body``'s, as its kind validated it.

    A folder carrying ``files`` is refused before any listing, and a folder under which the saver
    reads no stored file is refused, each naming the folder and its body member as ``field``.
    """
    placed = template_folders(body, kind_settings)
    for each in placed:
        if each.folder.files is not None:
            raise BadRequestError(
                f"{each.label}: files is the platform's; a save resolves them", extra={"field": each.field}
            )
    skills: list[StoredFolder] = []
    settings = copy.deepcopy(body.kind_settings)
    for each in placed:
        pinned = await _pinned(each)
        if each.place is None:
            skills.append(pinned)
        else:
            _put(settings, each.place, pinned)
    return body.model_copy(update={"skills": skills, "kind_settings": settings})


__all__ = ["pinned_template"]
