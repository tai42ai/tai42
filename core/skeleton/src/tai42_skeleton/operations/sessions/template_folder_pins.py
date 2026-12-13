"""The save's pin of a template's stored folders: each folder's files, listed once among those the saver may read.

A folder is the stored files whose id begins with ``<source>/``; the save lists that prefix and
keeps the ids the acting principal reads, so a version's files are fixed at its save. A source
that is no store key has no stored file under it.
"""

from __future__ import annotations

from tai42_contract.sessions import AgentTemplateBody, StoredFolder

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.ownership import records_in_reach
from tai42_skeleton.sessions.template_folders import STORED_FOLDER_FIELDS, TemplateFolder, template_folders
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


async def pinned_template(body: AgentTemplateBody) -> AgentTemplateBody:
    """``body`` with every stored folder's ``files`` pinned, nothing else of it changed.

    A folder carrying ``files``, whatever its value, is refused before any listing, and a folder
    under which the saver reads no stored file is refused, each naming the folder and its body
    member as ``field``.
    """
    placed = template_folders(body)
    for each in placed:
        if "files" in each.folder.model_fields_set:
            raise BadRequestError(
                f"{each.label}: files is the platform's; a save resolves them", extra={"field": each.field}
            )
    pinned: dict[str, list[StoredFolder]] = {field: [] for field, _ in STORED_FOLDER_FIELDS}
    for each in placed:
        pinned[each.field].append(each.folder.model_copy(update={"files": await _pinned_files(each)}))
    return body.model_copy(update=pinned)


__all__ = ["pinned_template"]
