"""The save's pin of a template's stored folders: each folder's files, listed once among those the saver may read.

A folder is the stored files whose id begins with ``<source>/``; the save lists that prefix and
keeps the ids the acting principal reads, so a version's files are fixed at its save.
"""

from __future__ import annotations

import copy
from collections.abc import MutableMapping
from typing import Any

from tai42_contract.sessions import AgentTemplateBody, StoredFolder
from tai42_contract.storage import directory_prefix

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import records_in_reach
from tai42_skeleton.sessions.template_folders import SettingsPlace, TemplateFolder, template_folders
from tai42_skeleton.storage.ownership import FILE_FEATURE, stored_file_ownership


async def _pinned(placed: TemplateFolder) -> StoredFolder:
    """``placed``'s folder with the files under its source the saver reads; a source at or above the root holds none."""
    folder = placed.folder
    refusal = BadRequestError(f"{placed.label}: no stored file under {folder.source}", extra={"field": placed.field})
    try:
        prefix = directory_prefix(folder.source)
    except ValueError as exc:
        raise refusal from exc
    listed = await stored_file_ownership().read_under(prefix)
    files = [resource_id for resource_id, _ in await records_in_reach(listed, feature=FILE_FEATURE)]
    if not files:
        raise refusal
    return folder.model_copy(update={"files": files})


def _put(settings: MutableMapping[str, Any], place: SettingsPlace, folder: StoredFolder) -> None:
    *path, last = place
    container: Any = settings
    for step in path:
        container = container[step]
    container[last] = folder.model_dump(mode="json")


async def pinned_template(body: AgentTemplateBody, settings_folders: list[TemplateFolder]) -> AgentTemplateBody:
    """``body`` with every stored folder's ``files`` pinned; ``settings_folders`` are those of its ``kind_settings``.

    A folder carrying ``files``, whatever its value, is refused before any listing, and a folder
    under which the saver reads no stored file is refused, each naming the folder and its body
    member as ``field``.
    """
    placed = template_folders(body, settings_folders)
    for each in placed:
        if "files" in each.folder.model_fields_set:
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
