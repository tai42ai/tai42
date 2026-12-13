"""The save's pin of a template's stored folders: each folder's files, listed once among those the saver may read.

A folder is the stored files whose id begins with ``<source>/``; the save lists that prefix and
keeps the ids the acting principal reads, so a version's files are fixed at its save. A source
that is no store key has no stored file under it.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import records_in_reach
from tai42_skeleton.sessions.template_folders import SettingsPlace, TemplateFolder, template_folders
from tai42_skeleton.storage.ownership import FILE_FEATURE, stored_file_ownership
from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path


async def _pinned_files(placed: TemplateFolder) -> list[str]:
    """The ids under ``placed``'s source the saver reads."""
    folder = placed.folder
    refusal = BadRequestError(f"{placed.label}: no stored file under {folder.source}", extra={"field": placed.field})
    try:
        safe_template_path(folder.source)
    except UnsafeTemplatePathError:
        raise refusal from None
    listed = await stored_file_ownership().read_under(f"{folder.source}/")
    files = [resource_id for resource_id, _ in await records_in_reach(listed, feature=FILE_FEATURE)]
    if not files:
        raise refusal
    return files


def _put(settings: dict[str, Any], placed: TemplateFolder, place: SettingsPlace, files: list[str], kind: str) -> None:
    """Write ``files`` into ``placed``'s folder's own mapping at ``place`` of ``settings``, its schema's dump.

    The dump holds the folder there unless the kind's own serializer moved it; that raises
    ``RuntimeError`` naming the kind and the folder.
    """
    moved = RuntimeError(
        f"kind {kind}: its schema's dump holds no folder {placed.folder.name} from {placed.folder.source}"
        f" at {placed.label}"
    )
    target: Any = settings
    try:
        for step in place:
            target = target[step]
        held = (target["name"], target["source"]) == (placed.folder.name, placed.folder.source)
    except (KeyError, IndexError, TypeError) as exc:
        raise moved from exc
    if not held:
        raise moved
    target["files"] = files


async def pinned_template(
    body: AgentTemplateBody, settings: dict[str, Any], settings_folders: list[TemplateFolder]
) -> AgentTemplateBody:
    """``body`` with every stored folder's ``files`` pinned, storing ``settings``, its ``kind_settings``'s dump.

    ``settings_folders`` are the folders of ``settings``. A folder carrying ``files``, whatever
    its value, is refused before any listing, and a folder under which the saver reads no stored
    file is refused, each naming the folder and its body member as ``field``.
    """
    placed = template_folders(body, settings_folders)
    for each in placed:
        if "files" in each.folder.model_fields_set:
            raise BadRequestError(
                f"{each.label}: files is the platform's; a save resolves them", extra={"field": each.field}
            )
    skills: list[StoredFolder] = []
    for each in placed:
        files = await _pinned_files(each)
        if each.place is None:
            skills.append(each.folder.model_copy(update={"files": files}))
        else:
            _put(settings, each, each.place, files, body.kind)
    return body.model_copy(update={"skills": skills, "kind_settings": settings})


__all__ = ["pinned_template"]
